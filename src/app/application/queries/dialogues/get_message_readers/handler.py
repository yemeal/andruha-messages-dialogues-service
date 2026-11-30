from app.application.commands.groups.limits import MAX_GROUP_COMMAND_ATTEMPTS
from app.application.dto.receipts import MessageReaderDTO
from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.exceptions.groups import (
    GroupReadConflictError,
    MessageNotFoundError,
)
from app.application.ports.persistence.repositories.dialog_lookup import DialogKind
from app.application.ports.queries.messages import MessageReadsProtocol
from app.application.ports.queries.receipts import ReceiptReadsProtocol
from app.application.queries.dialogues.get_dialog_kind.handler import (
    GetDialogKindHandler,
)
from app.application.queries.dialogues.get_dialog_kind.query import GetDialogKindQuery
from app.application.queries.dialogues.get_message_readers.query import (
    GetMessageReadersQuery,
)
from app.application.queries.dialogues.get_message_readers.result import (
    GetMessageReadersResult,
)


class GetMessageReadersHandler:
    def __init__(
        self,
        access: GetDialogKindHandler,
        messages: MessageReadsProtocol,
        receipts: ReceiptReadsProtocol,
    ) -> None:
        self._access = access
        self._messages = messages
        self._receipts = receipts

    async def __call__(self, query: GetMessageReadersQuery) -> GetMessageReadersResult:
        access = GetDialogKindQuery(actor_id=query.actor_id, dialog_id=query.dialog_id)
        for _ in range(MAX_GROUP_COMMAND_ATTEMPTS):
            kind, revision = await self._access.resolve(access)
            try:
                message = await self._messages.get_message_by_id(
                    query.dialog_id, query.message_id, at_revision=revision
                )
                if message is None:
                    raise MessageNotFoundError(query.message_id)
                if kind is DialogKind.SAVED:
                    return GetMessageReadersResult(items=(), next_after=None)
                scanned, more = await self._receipts.reader_page(
                    query.dialog_id, after=query.after, at_revision=revision
                )
            except GroupReadConflictError:
                continue
            eligible = tuple(
                MessageReaderDTO(
                    reader_id=watermark.user_id, status_version=watermark.version
                )
                for watermark in scanned
                if watermark.user_id != message.sender_id
                and watermark.is_read(message.position)
            )
            if len(eligible) > query.limit:
                next_after = eligible[query.limit - 1].reader_id
            else:
                next_after = scanned[-1].user_id if more else None
            return GetMessageReadersResult(
                items=eligible[: query.limit], next_after=next_after
            )
        raise StorageUnavailableError("Message readers revision kept changing")
