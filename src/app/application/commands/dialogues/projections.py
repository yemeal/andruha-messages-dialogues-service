import asyncio
from itertools import batched
from uuid import UUID

from app.application.exceptions.dependencies import ProjectionUnavailableError
from app.application.exceptions.dialogues import DialogProjectionsIncompleteError
from app.application.ports.projections.dialogues import DialogProjectionsProtocol
from app.domain.aggregates.direct_dialog import DirectDialog
from app.domain.aggregates.group_dialog import GroupDialog
from app.domain.aggregates.saved_dialog import SavedDialog

GROUP_PROJECTION_CONCURRENCY = 8


async def ensure_dialog_projections(
    projections: DialogProjectionsProtocol,
    dialog: DirectDialog | SavedDialog | GroupDialog,
    users: tuple[UUID, ...],
) -> None:
    async def ensure(user_id: UUID) -> None:
        try:
            await projections.ensure_for_user(user_id, dialog)
        except ProjectionUnavailableError as error:
            raise DialogProjectionsIncompleteError(dialog.id, user_id) from error

    if not users or not isinstance(dialog, GroupDialog):
        for user_id in users:
            await ensure(user_id)
        return
    # При создании карточка владельца должна появиться первой.
    if users[0] == dialog.owner_id:
        await ensure(users[0])
        users = users[1:]
    for batch in batched(users, GROUP_PROJECTION_CONCURRENCY, strict=False):
        outcomes = await asyncio.gather(
            *(ensure(user_id) for user_id in batch), return_exceptions=True
        )
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                raise outcome
