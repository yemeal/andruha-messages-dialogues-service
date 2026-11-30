from collections.abc import Callable
from datetime import datetime

from app.application.commands.groups.limits import MAX_GROUP_COMMAND_ATTEMPTS
from app.application.commands.messaging.delete_message.command import (
    DeleteMessageCommand,
)
from app.application.dto.messages import MessageTombstoneDTO
from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.exceptions.groups import (
    ConcurrentModificationError,
    DialogNotFoundError,
    GroupReadConflictError,
    MessageEditConflictError,
    MessageNotFoundError,
)
from app.application.ports.persistence.models import DeleteMessageIntent, DialogSnapshot
from app.application.ports.persistence.repositories.group_commands import (
    MessageDeleteRepositoryProtocol,
)
from app.domain.aggregates.group_dialog import GroupDialog


class DeleteMessageHandler[Snapshot: DialogSnapshot]:
    def __init__(
        self,
        messages: MessageDeleteRepositoryProtocol[Snapshot],
        clock: Callable[[], datetime],
        *,
        enabled: bool = True,
    ) -> None:
        self._messages = messages
        self._clock = clock
        self._enabled = enabled

    async def __call__(self, command: DeleteMessageCommand) -> MessageTombstoneDTO:
        if not self._enabled:
            raise StorageUnavailableError("Message deletion is disabled")
        intent = DeleteMessageIntent(
            dialog_id=command.dialog_id,
            actor_id=command.actor_id,
            message_id=command.message_id,
        )
        for _ in range(MAX_GROUP_COMMAND_ATTEMPTS):
            snapshot = await self._messages.get_by_id(command.dialog_id)
            if snapshot is None:
                raise DialogNotFoundError(command.dialog_id)
            dialog = snapshot.dialog
            dialog.require_can_read(command.actor_id)
            try:
                accepted = await self._messages.get_delete_result(
                    command.dialog_id, command.command_id, at_revision=snapshot.revision
                )
                if accepted is not None and accepted.intent != intent:
                    raise MessageEditConflictError("Delete operation intent conflicts")
                message = await self._messages.get_message_by_id(
                    command.dialog_id, command.message_id, at_revision=snapshot.revision
                )
            except GroupReadConflictError:
                continue
            if message is None:
                raise MessageNotFoundError(command.message_id)
            owner_id = dialog.owner_id if isinstance(dialog, GroupDialog) else None
            if accepted is not None:
                message.require_can_delete(command.actor_id, owner_id)
                if await self._messages.try_commit(
                    snapshot, None, command_id=command.command_id
                ):
                    return accepted.result
                continue
            candidate = message.model_copy(deep=True)
            changed = candidate.delete(
                actor_id=command.actor_id, group_owner_id=owner_id, now=self._clock()
            )
            result = MessageTombstoneDTO.from_domain(candidate)
            if await self._messages.try_commit_delete(
                snapshot,
                candidate if changed else None,
                command_id=command.command_id,
                intent=intent,
                result=result,
            ):
                return result
        raise ConcurrentModificationError("Message deletion revision kept changing")
