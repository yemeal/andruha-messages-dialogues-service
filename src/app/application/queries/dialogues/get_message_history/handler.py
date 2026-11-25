from app.application.dto.messages import MessageDTO
from app.application.ports.reading import MessageReadsProtocol
from app.application.queries.dialogues.get_dialog_kind.handler import (
    GetDialogKindHandler,
)
from app.application.queries.dialogues.get_dialog_kind.query import GetDialogKindQuery
from app.application.queries.dialogues.get_message_history.query import (
    GetMessageHistoryQuery,
)
from app.application.queries.dialogues.get_message_history.result import (
    GetMessageHistoryResult,
)


class GetMessageHistoryHandler:
    def __init__(
        self, get_dialog_kind: GetDialogKindHandler, messages: MessageReadsProtocol
    ) -> None:
        self._get_dialog_kind = get_dialog_kind
        self._messages = messages

    async def __call__(self, query: GetMessageHistoryQuery) -> GetMessageHistoryResult:
        await self._get_dialog_kind(
            GetDialogKindQuery(actor_id=query.actor_id, dialog_id=query.dialog_id)
        )
        items, upper = await self._messages.history(
            query.dialog_id, after=query.after, through=query.through, limit=query.limit
        )
        return GetMessageHistoryResult(
            items=tuple(MessageDTO.from_domain(item) for item in items), through=upper
        )
