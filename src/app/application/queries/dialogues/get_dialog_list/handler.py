from app.application.dto.dialogues import DialogBatch
from app.application.ports.queries.dialogues import DialogCardReadsProtocol
from app.application.queries.dialogues.get_dialog_list.query import GetDialogListQuery


class GetDialogListHandler:
    def __init__(self, users: DialogCardReadsProtocol) -> None:
        self._users = users

    async def __call__(self, query: GetDialogListQuery) -> DialogBatch:
        return await self._users.dialogs(
            query.actor_id,
            after=query.after,
            through=query.through,
            limit=query.limit,
            include_groups=query.include_groups,
        )
