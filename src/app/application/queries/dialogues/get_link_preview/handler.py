from itertools import islice

from app.application.dto.messages import MessageDTO
from app.application.exceptions.groups import MessageNotFoundError
from app.application.ports.queries.link_previews import (
    LinkPreview,
    LinkPreviews,
    PreviewUnavailableError,
)
from app.application.queries.dialogues.get_link_preview.query import GetLinkPreviewQuery
from app.application.queries.dialogues.get_message_by_id.handler import (
    GetMessageByIdHandler,
)
from app.application.queries.dialogues.get_message_by_id.query import (
    GetMessageByIdQuery,
)
from app.domain.value_objects.message_link import message_links


class GetLinkPreviewHandler:
    """Проверяет доступ и версию до и после обращения к обработчику ссылок."""

    def __init__(
        self, messages: GetMessageByIdHandler, previews: LinkPreviews | None
    ) -> None:
        self._messages = messages
        self._previews = previews

    async def __call__(self, query: GetLinkPreviewQuery) -> LinkPreview:
        lookup = GetMessageByIdQuery(
            actor_id=query.actor_id,
            dialog_id=query.dialog_id,
            message_id=query.message_id,
        )
        message = await self._messages(lookup)
        if not isinstance(message, MessageDTO) or message.version != query.version:
            raise MessageNotFoundError(query.message_id)
        url = next(islice(message_links(message.text or ""), query.ordinal, None), None)
        if url is None:
            raise MessageNotFoundError(query.message_id)
        if self._previews is None:
            raise PreviewUnavailableError()
        result = await self._previews.get(url)
        current = await self._messages(lookup)
        if not isinstance(current, MessageDTO) or current.version != query.version:
            raise MessageNotFoundError(query.message_id)
        return result
