from collections.abc import Callable
from datetime import datetime

from app.application.commands.groups.leave_group.command import LeaveGroupCommand
from app.application.commands.groups.limits import MAX_GROUP_COMMAND_ATTEMPTS
from app.application.dto.groups import GroupDialogDTO
from app.application.exceptions.groups import (
    ConcurrentModificationError,
    DialogNotFoundError,
    GroupMembershipConflictError,
    GroupReadConflictError,
    InvalidGroupCasRetryAttemptsError,
)
from app.application.ports.persistence.models import (
    GroupMembershipIntent,
    MembershipAction,
)
from app.application.ports.persistence.repositories.group_commands import (
    GroupMembershipRepositoryProtocol,
)
from app.application.ports.projections.dialogues import (
    GroupDepartureEvent,
    GroupRemovalNotifications,
)


class LeaveGroupHandler:
    def __init__(
        self,
        groups: GroupMembershipRepositoryProtocol,
        clock: Callable[[], datetime],
        *,
        notifications: GroupRemovalNotifications | None = None,
        max_attempts: int = MAX_GROUP_COMMAND_ATTEMPTS,
    ) -> None:
        if max_attempts < 1:
            raise InvalidGroupCasRetryAttemptsError(max_attempts)
        self._groups = groups
        self._notifications = notifications
        self._clock = clock
        self._max_attempts = max_attempts

    async def __call__(self, command: LeaveGroupCommand) -> GroupDialogDTO:
        result = await self._accept(command)
        if self._notifications is not None:
            await self._notifications.ensure_removal_notice(
                command.actor_id,
                command.dialog_id,
                command.command_id,
                GroupDepartureEvent.LEFT,
            )
        return result

    async def _accept(self, command: LeaveGroupCommand) -> GroupDialogDTO:
        intent = GroupMembershipIntent(
            dialog_id=command.dialog_id,
            actor_id=command.actor_id,
            user_id=command.actor_id,
            action=MembershipAction.LEAVE,
        )
        for _ in range(self._max_attempts):
            snapshot = await self._groups.get_by_id(command.dialog_id)
            if snapshot is None:
                raise DialogNotFoundError(command.dialog_id)
            try:
                accepted = await self._groups.get_membership_result(
                    command.dialog_id, command.command_id, at_revision=snapshot.revision
                )
            except GroupReadConflictError:
                continue
            # A former member can still confirm their own accepted leave.
            if accepted is not None and accepted.intent == intent:
                return accepted.result
            snapshot.dialog.require_can_read(command.actor_id)
            if accepted is not None:
                raise GroupMembershipConflictError()
            group = snapshot.dialog.model_copy(deep=True)
            group.remove_member(
                command.actor_id, now=self._clock(), actor_id=command.actor_id
            )
            if await self._groups.try_commit_membership(
                snapshot, group, command_id=command.command_id, intent=intent
            ):
                return GroupDialogDTO.from_domain(group)

        raise ConcurrentModificationError("Group membership revision kept changing")
