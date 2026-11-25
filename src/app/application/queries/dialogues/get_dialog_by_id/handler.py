from app.application.dto.reading import DialogSummary
from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.ports.reading import UserReadsProtocol
from app.application.queries.dialogues.get_dialog_by_id.query import GetDialogByIdQuery
from app.application.queries.dialogues.get_dialog_kind.handler import (
    GetDialogKindHandler,
)
from app.application.queries.dialogues.get_dialog_kind.query import GetDialogKindQuery


class GetDialogByIdHandler:
    def __init__(
        self, get_dialog_kind: GetDialogKindHandler, users: UserReadsProtocol
    ) -> None:
        self._get_dialog_kind = get_dialog_kind
        self._users = users

    async def __call__(self, query: GetDialogByIdQuery) -> DialogSummary:
        await self._get_dialog_kind(
            GetDialogKindQuery(actor_id=query.actor_id, dialog_id=query.dialog_id)
        )
        result = await self._users.get_dialog(query.actor_id, query.dialog_id)
        if result is None:
            raise StorageUnavailableError("Dialog projection is incomplete")
        return result
