"""Versioned message changes in the same Cassandra journal as group commands."""

import asyncio
from typing import TYPE_CHECKING
from uuid import UUID

from pydantic import BaseModel, TypeAdapter

from app.application.dto.messages import EditGroupMessageTextResult, MessageTombstoneDTO
from app.application.events.factory import EventFactory, message_event_for_recipient
from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.exceptions.groups import MessageEditConflictError
from app.application.ports.persistence.models import (
    DeleteMessageAcceptance,
    DeleteMessageIntent,
    DialogSnapshot,
    MessageEditAcceptance,
    MessageEditIntent,
)
from app.domain.aggregates.direct_dialog import DirectDialog
from app.domain.aggregates.group_dialog import GroupDialog
from app.domain.aggregates.message import Message
from app.infrastructure.persistence.cassandra.driver.records import storage_boundary
from app.infrastructure.persistence.cassandra.driver.statements import (
    conditional_write,
)
from app.infrastructure.persistence.cassandra.limits import (
    MAX_ATTEMPTS,
)
from app.infrastructure.persistence.cassandra.recovery.outbox import CassandraOutbox
from app.infrastructure.persistence.cassandra.recovery.work import CassandraWork
from app.infrastructure.persistence.cassandra.repositories.message_acceptance import (
    CHANGE_KINDS,
    DELETE_KIND,
    EDIT_KIND,
    MessageChange,
)

if TYPE_CHECKING:
    from app.infrastructure.persistence.cassandra.projections.views import (
        CassandraMessageViews,
    )


EDIT_INTENT = TypeAdapter(MessageEditIntent)
DELETE_INTENT = TypeAdapter(DeleteMessageIntent)


class _ChangeWork(BaseModel):
    dialog_id: UUID
    command_id: UUID
    revision: int

    @property
    def key(self) -> str:
        return f"{self.dialog_id}:{self.command_id}@{self.revision}"


class CassandraMessageChanges:
    def __init__(self, views: CassandraMessageViews) -> None:
        self.views = views
        self.journal = views.groups
        self.work = CassandraWork(views.session, kind="message-changes")
        self.outbox = CassandraOutbox(views.session)
        self.events = EventFactory()

    @storage_boundary
    async def get_by_id(self, dialog_id: UUID) -> DialogSnapshot | None:
        return await self.journal.get_dialog_snapshot(dialog_id)

    async def get_message_by_id(
        self, dialog_id: UUID, message_id: UUID, *, at_revision: int
    ) -> Message | None:
        return await self.views.get_message(
            dialog_id, message_id, at_revision=at_revision
        )

    @storage_boundary
    async def get_edit_result(
        self, dialog_id: UUID, command_id: UUID, *, at_revision: int
    ) -> MessageEditAcceptance | None:
        accepted = await self.journal.command_at_revision(
            dialog_id, command_id, at_revision
        )
        if accepted is None:
            return None
        if accepted.command_kind != EDIT_KIND:
            raise MessageEditConflictError("Command kind conflicts")
        result = MessageChange.model_validate_json(accepted.result).result
        if not isinstance(result, EditGroupMessageTextResult):
            raise StorageUnavailableError("Message edit result is invalid")
        return MessageEditAcceptance(
            intent=EDIT_INTENT.validate_json(accepted.intent),
            result=result,
        )

    @storage_boundary
    async def get_delete_result(
        self, dialog_id: UUID, command_id: UUID, *, at_revision: int
    ) -> DeleteMessageAcceptance | None:
        accepted = await self.journal.command_at_revision(
            dialog_id, command_id, at_revision
        )
        if accepted is None:
            return None
        if accepted.command_kind != DELETE_KIND:
            raise MessageEditConflictError("Command kind conflicts")
        result = MessageChange.model_validate_json(accepted.result).result
        if not isinstance(result, MessageTombstoneDTO):
            raise StorageUnavailableError("Message deletion result is invalid")
        return DeleteMessageAcceptance(
            intent=DELETE_INTENT.validate_json(accepted.intent), result=result
        )

    @storage_boundary
    async def try_commit(
        self, expected: DialogSnapshot, mutation: None, *, command_id: UUID
    ) -> bool:
        return await self.journal.confirm_revision(
            expected.dialog.id, expected.revision
        )

    @storage_boundary
    async def try_commit_edit(
        self,
        expected: DialogSnapshot,
        candidate: Message | None,
        *,
        command_id: UUID,
        intent: MessageEditIntent,
        result: EditGroupMessageTextResult,
    ) -> bool:
        return await self._commit(
            expected,
            candidate,
            command_id,
            EDIT_KIND,
            EDIT_INTENT.dump_json(intent).decode(),
            result,
        )

    @storage_boundary
    async def try_commit_delete(
        self,
        expected: DialogSnapshot,
        candidate: Message | None,
        *,
        command_id: UUID,
        intent: DeleteMessageIntent,
        result: MessageTombstoneDTO,
    ) -> bool:
        return await self._commit(
            expected,
            candidate,
            command_id,
            DELETE_KIND,
            DELETE_INTENT.dump_json(intent).decode(),
            result,
        )

    async def _commit(
        self,
        expected: DialogSnapshot,
        candidate: Message | None,
        command_id: UUID,
        kind: str,
        intent_json: str,
        result: EditGroupMessageTextResult | MessageTombstoneDTO,
    ) -> bool:
        task = _ChangeWork(
            dialog_id=expected.dialog.id,
            command_id=command_id,
            revision=expected.revision,
        )
        dialog = expected.dialog
        if isinstance(dialog, GroupDialog):
            recipients = tuple(sorted(dialog.members))
        elif isinstance(dialog, DirectDialog):
            recipients = dialog.as_tuple
        else:
            recipients = (dialog.user_id,)
        record = MessageChange(
            result=result,
            candidate=candidate,
            recipients=recipients if candidate else (),
            event=self.events.create_message_change(
                message=candidate,
                target_user_id=recipients[0],
                correlation_id=command_id,
            )
            if candidate
            else None,
        )
        await self.work.enqueue(task.key, task.model_dump_json())
        applied = await self.journal.commit_command(
            task.dialog_id,
            task.revision,
            command_id,
            kind,
            intent_json,
            record.model_dump_json(),
        )
        await self._finish(task)
        return applied

    async def _finish(self, task: _ChangeWork) -> None:
        dialog_id = task.dialog_id
        for _ in range(MAX_ATTEMPTS):
            head = await self.journal.revision(dialog_id)
            if head is None:
                raise StorageUnavailableError("Message dialog is missing")
            record = await self.journal.working_command(dialog_id, task.command_id)
            if record is None:
                if head.revision == task.revision:
                    # A worker may see a task before the sender reaches the LWT.
                    # Fence that attempt before discarding its recovery entry.
                    await self.views.session.execute(
                        conditional_write(
                            "UPDATE canonical_rows SET revision=%s WHERE dialog_id=%s "
                            "AND row_key='state' IF revision=%s",
                            partition=dialog_id,
                        ),
                        (head.revision + 1, dialog_id, head.revision),
                    )
                    continue
                break
            if record.command_kind not in CHANGE_KINDS:
                break
            change = MessageChange.model_validate_json(record.result)
            await self._project(task, change)
            if await self.journal.archive_command(
                dialog_id, head, "command:" + str(task.command_id), record
            ):
                break
        else:
            raise StorageUnavailableError("Message change retirement is busy")
        await self.work.remove(task.key, task.model_dump_json())

    async def _project(self, task: _ChangeWork, change: MessageChange) -> None:
        if change.candidate is None:
            return
        if change.event is None:
            raise StorageUnavailableError("Message change event is missing")
        message = change.candidate
        template = change.event
        await self.views.store_message_update(message)
        current = await self.get_by_id(task.dialog_id)
        if current is None:
            raise StorageUnavailableError("Message dialog is missing")
        dialog = current.dialog

        async def publish(batch: tuple[UUID, ...]) -> None:
            events = tuple(
                message_event_for_recipient(template, user_id)
                for user_id in batch
                if user_id in dialog
            )
            await asyncio.gather(
                *(
                    self.views.project_message(
                        UUID(event.key),
                        dialog,
                        message,
                        event_id=event.id,
                        event_type=event.type,
                    )
                    for event in events
                )
            )
            await self.outbox.save_messages(events)

        await self.journal.publish_in_batches(
            task.dialog_id, task.command_id, change.recipients, publish
        )

    @storage_boundary
    async def repair_pending(self, limit: int) -> int:
        tasks = await self.work.pending(limit=limit)
        for item in tasks:
            await self._finish(_ChangeWork.model_validate_json(item.payload))
        return len(tasks)
