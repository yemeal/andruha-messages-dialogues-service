from app.application.dto.groups import GroupDialogDTO
from app.application.exceptions.groups import DialogNotFoundError
from app.application.ports.persistence.repositories.group_commands import (
    GroupRevisionRepositoryProtocol,
)
from app.application.queries.groups.get_group_by_id.query import GetGroupByIdQuery


class GetGroupByIdHandler:
    def __init__(self, groups: GroupRevisionRepositoryProtocol) -> None:
        self._groups = groups

    async def __call__(self, query: GetGroupByIdQuery) -> GroupDialogDTO:
        snapshot = await self._groups.get_by_id(query.dialog_id)
        if snapshot is None:
            raise DialogNotFoundError(query.dialog_id)
        snapshot.dialog.require_can_read(query.actor_id)
        return GroupDialogDTO.from_domain(snapshot.dialog)
