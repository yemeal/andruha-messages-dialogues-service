from app.application.commands.groups.limits import MAX_GROUP_COMMAND_ATTEMPTS
from app.application.dto.messages import message_snapshot
from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.exceptions.groups import GroupReadConflictError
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
        access = GetDialogKindQuery(actor_id=query.actor_id, dialog_id=query.dialog_id)
        for _ in range(MAX_GROUP_COMMAND_ATTEMPTS):
            _, revision = await self._get_dialog_kind.resolve(access)
            try:
                items, upper = await self._messages.history(
                    query.dialog_id,
                    after=query.after,
                    through=query.through,
                    limit=query.limit,
                    at_revision=revision,
                )
            except GroupReadConflictError:
                continue
            return GetMessageHistoryResult(
                items=tuple(message_snapshot(item) for item in items), through=upper
            )
        raise StorageUnavailableError("Dialog history revision kept changing")
