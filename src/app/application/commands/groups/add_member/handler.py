from collections.abc import Callable
from datetime import datetime

from app.application.commands.groups.add_member.command import AddGroupMemberCommand
from app.application.commands.groups.limits import MAX_GROUP_COMMAND_ATTEMPTS
from app.application.dto.groups import GroupDialogDTO
from app.application.exceptions.groups import (
    ConcurrentModificationError,
    DialogNotFoundError,
    GroupMembershipConflictError,
    GroupReadConflictError,
    InvalidGroupCasRetryAttemptsError,
)
from app.application.ports.identity.registered_users import RegisteredUsersProtocol
from app.application.ports.persistence.models import (
    GroupMembershipIntent,
    MembershipAction,
)
from app.application.ports.persistence.repositories.group_commands import (
    GroupMembershipRepositoryProtocol,
)
from app.application.ports.projections.dialogues import DialogProjectionsProtocol


class AddGroupMemberHandler:
    def __init__(
        self,
        groups: GroupMembershipRepositoryProtocol,
        registered_users: RegisteredUsersProtocol,
        clock: Callable[[], datetime],
        *,
        projections: DialogProjectionsProtocol | None = None,
        max_attempts: int = MAX_GROUP_COMMAND_ATTEMPTS,
    ) -> None:
        if max_attempts < 1:
            raise InvalidGroupCasRetryAttemptsError(max_attempts)
        self._groups = groups
        self._registered_users = registered_users
        self._clock = clock
        self._projections = projections
        self._max_attempts = max_attempts

    async def __call__(self, command: AddGroupMemberCommand) -> GroupDialogDTO:
        result = await self._accept(command)
        if self._projections is not None:
            current = await self._groups.get_by_id(command.dialog_id)
            if current is None:
                raise DialogNotFoundError(command.dialog_id)
            current.dialog.require_can_read(command.actor_id)
            if command.user_id in current.dialog:
                await self._projections.ensure_for_user(command.user_id, current.dialog)
        return result

    async def _accept(self, command: AddGroupMemberCommand) -> GroupDialogDTO:
        intent = GroupMembershipIntent(
            dialog_id=command.dialog_id,
            actor_id=command.actor_id,
            user_id=command.user_id,
            action=MembershipAction.ADD,
        )
        for _ in range(self._max_attempts):
            snapshot = await self._groups.get_by_id(command.dialog_id)
            if snapshot is None:
                raise DialogNotFoundError(command.dialog_id)
            snapshot.dialog.require_can_read(command.actor_id)
            try:
                accepted = await self._groups.get_membership_result(
                    command.dialog_id, command.command_id, at_revision=snapshot.revision
                )
            except GroupReadConflictError:
                continue
            if accepted is not None:
                if accepted.intent != intent:
                    raise GroupMembershipConflictError()
                return accepted.result
            group = snapshot.dialog.model_copy(deep=True)
            group.add_member(
                command.user_id, now=self._clock(), actor_id=command.actor_id
            )
            await self._registered_users.require_registered(command.user_id)
            if await self._groups.try_commit_membership(
                snapshot, group, command_id=command.command_id, intent=intent
            ):
                return GroupDialogDTO.from_domain(group)

        raise ConcurrentModificationError("Group membership revision kept changing")
