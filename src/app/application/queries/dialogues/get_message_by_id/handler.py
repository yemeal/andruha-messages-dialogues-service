from app.application.commands.groups.limits import MAX_GROUP_COMMAND_ATTEMPTS
from app.application.dto.messages import MessageSnapshotDTO, message_snapshot
from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.exceptions.groups import (
    GroupReadConflictError,
    MessageNotFoundError,
)
from app.application.ports.queries.messages import MessageReadsProtocol
from app.application.queries.dialogues.get_dialog_kind.handler import (
    GetDialogKindHandler,
)
from app.application.queries.dialogues.get_dialog_kind.query import GetDialogKindQuery
from app.application.queries.dialogues.get_message_by_id.query import (
    GetMessageByIdQuery,
)


class GetMessageByIdHandler:
    def __init__(
        self, get_dialog_kind: GetDialogKindHandler, messages: MessageReadsProtocol
    ) -> None:
        self._get_dialog_kind = get_dialog_kind
        self._messages = messages

    async def __call__(self, query: GetMessageByIdQuery) -> MessageSnapshotDTO:
        access = GetDialogKindQuery(actor_id=query.actor_id, dialog_id=query.dialog_id)
        for _ in range(MAX_GROUP_COMMAND_ATTEMPTS):
            _, revision = await self._get_dialog_kind.resolve(access)
            try:
                message = await self._messages.get_message_by_id(
                    query.dialog_id, query.message_id, at_revision=revision
                )
            except GroupReadConflictError:
                continue
            if message is None:
                raise MessageNotFoundError(query.message_id)
            return message_snapshot(message)
        raise StorageUnavailableError("Dialog message revision kept changing")
