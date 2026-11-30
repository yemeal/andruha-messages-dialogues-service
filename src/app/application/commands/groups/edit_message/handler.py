from collections.abc import Callable
from datetime import datetime

from app.application.commands.groups.edit_message.command import (
    EditMessageTextCommand,
)
from app.application.commands.groups.edit_message.result import (
    EditGroupMessageTextResult,
)
from app.application.commands.groups.limits import MAX_GROUP_COMMAND_ATTEMPTS
from app.application.dto.messages import MessageDTO, MessageTombstoneDTO
from app.application.exceptions.groups import (
    ConcurrentModificationError,
    DialogNotFoundError,
    GroupReadConflictError,
    InvalidGroupCasRetryAttemptsError,
    MessageEditConflictError,
    MessageNotFoundError,
    MessageVersionConflictError,
)
from app.application.ports.persistence.models import (
    DialogSnapshot,
    GroupSnapshot,
    MessageEditIntent,
)
from app.application.ports.persistence.repositories.group_commands import (
    MessageEditRepositoryProtocol,
)
from app.domain.aggregates.group_dialog import GroupDialog
from app.domain.aggregates.message import Message
from app.domain.exceptions.messages import MessageDeletedError
from app.domain.value_objects.message_text import MessageText


class EditMessageTextHandler[Snapshot: DialogSnapshot]:
    def __init__(
        self,
        messages: MessageEditRepositoryProtocol[Snapshot],
        clock: Callable[[], datetime],
        *,
        max_attempts: int = MAX_GROUP_COMMAND_ATTEMPTS,
    ) -> None:
        if max_attempts < 1:
            raise InvalidGroupCasRetryAttemptsError(max_attempts)
        self._messages = messages
        self._clock = clock
        self._max_attempts = max_attempts

    async def __call__(
        self, command: EditMessageTextCommand
    ) -> EditGroupMessageTextResult:
        text = command.new_text
        if text is not None and command.expected_version is not None:
            text = MessageText(value=text).value
        intent = MessageEditIntent(
            dialog_id=command.dialog_id,
            actor_id=command.actor_id,
            message_id=command.message_id,
            new_text=text,
            expected_version=command.expected_version,
        )
        for _ in range(self._max_attempts):
            snapshot = await self._messages.get_by_id(command.dialog_id)
            if snapshot is None:
                raise DialogNotFoundError(command.dialog_id)

            snapshot.dialog.require_can_read(command.actor_id)

            try:
                accepted = await self._messages.get_edit_result(
                    command.dialog_id, command.command_id, at_revision=snapshot.revision
                )
                if accepted is not None and accepted.intent != intent:
                    raise MessageEditConflictError("Edit operation intent conflicts")
                message = await self._messages.get_message_by_id(
                    command.dialog_id,
                    command.message_id,
                    at_revision=snapshot.revision,
                )
            except GroupReadConflictError:
                continue

            if message is None:
                raise MessageNotFoundError(command.message_id)
            message.require_author(command.actor_id)
            if accepted is not None:
                if await self._messages.try_commit(
                    snapshot, None, command_id=command.command_id
                ):
                    return self._visible_result(message, accepted.result)
                continue
            if message.is_deleted:
                raise MessageDeletedError()
            if (
                command.expected_version is not None
                and message.version != command.expected_version
            ):
                raise MessageVersionConflictError()

            candidate = message.model_copy(deep=True)
            changed = candidate.edit_text(
                actor_id=command.actor_id,
                text=command.new_text,
                now=self._clock(),
            )

            result = EditGroupMessageTextResult(
                message=MessageDTO.from_domain(candidate),
                group_version=(
                    snapshot.dialog.version
                    if isinstance(snapshot.dialog, GroupDialog)
                    else None
                ),
                changed=changed,
            )
            if await self._messages.try_commit_edit(
                snapshot,
                candidate if changed else None,
                command_id=command.command_id,
                intent=intent,
                result=result,
            ):
                return await self._confirmed_result(command, result)

        raise ConcurrentModificationError("Message edit revision kept changing")

    async def _confirmed_result(
        self, command: EditMessageTextCommand, result: EditGroupMessageTextResult
    ) -> EditGroupMessageTextResult:
        # Projection may have overlapped a deletion or revocation after acceptance.
        for _ in range(self._max_attempts):
            snapshot = await self._messages.get_by_id(command.dialog_id)
            if snapshot is None:
                raise DialogNotFoundError(command.dialog_id)
            snapshot.dialog.require_can_read(command.actor_id)
            try:
                message = await self._messages.get_message_by_id(
                    command.dialog_id, command.message_id, at_revision=snapshot.revision
                )
            except GroupReadConflictError:
                continue
            if message is None:
                raise MessageNotFoundError(command.message_id)
            return self._visible_result(message, result)
        raise ConcurrentModificationError("Message edit result is busy")

    @staticmethod
    def _visible_result(
        message: Message, result: EditGroupMessageTextResult
    ) -> EditGroupMessageTextResult:
        if message.is_deleted:
            return result.model_copy(
                update={"message": MessageTombstoneDTO.from_domain(message)}
            )
        return result


class EditGroupMessageTextHandler(EditMessageTextHandler[GroupSnapshot]):
    def __init__(
        self,
        groups: MessageEditRepositoryProtocol[GroupSnapshot],
        clock: Callable[[], datetime],
        *,
        max_attempts: int = MAX_GROUP_COMMAND_ATTEMPTS,
    ) -> None:
        super().__init__(groups, clock, max_attempts=max_attempts)
