"""
Находит незавершённые проекции групп после перезапуска и сверяет ревизии изменений.
"""

import asyncio
from dataclasses import replace
from hashlib import sha256
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from pydantic import BaseModel

from app.application.commands.dialogues.projections import ensure_dialog_projections
from app.application.dto.groups import GroupDialogDTO
from app.application.events.factory import EventFactory
from app.application.events.models import GroupLifecycleType
from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.ports.persistence.models import (
    GroupCreationAcceptance,
    GroupCreationIntent,
    GroupSnapshot,
    MembershipAction,
)
from app.application.ports.projections.dialogues import GroupDepartureEvent
from app.domain.aggregates.group_dialog import GroupDialog
from app.infrastructure.persistence.cassandra.driver.records import storage_boundary
from app.infrastructure.persistence.cassandra.limits import MAX_ATTEMPTS
from app.infrastructure.persistence.cassandra.projections.journal import (
    GroupChangeNotice,
    RemovalNotice,
)
from app.infrastructure.persistence.cassandra.recovery.outbox import CassandraOutbox
from app.infrastructure.persistence.cassandra.recovery.work import (
    CassandraWork,
    WorkItem,
)
from app.infrastructure.persistence.cassandra.repositories.group_commands import (
    CREATION_INTENT,
    MEMBERSHIP_INTENT,
    CassandraGroupCommands,
)

if TYPE_CHECKING:
    from app.infrastructure.persistence.cassandra.projections.views import (
        CassandraMessageViews,
    )


class PreparedChange(BaseModel):
    candidate: GroupDialog
    command_id: UUID
    kind: str
    intent: str
    revision: int

    @property
    def key(self) -> str:
        # Different concurrent candidates may have distinct timestamps or revisions.
        return sha256(self.model_dump_json().encode()).hexdigest()


class RecoverableGroupCommands(CassandraGroupCommands):
    def __init__(
        self, views: CassandraMessageViews, *, outbox: CassandraOutbox | None = None
    ) -> None:
        super().__init__(views.session)
        self.views = views
        self.outbox = outbox
        self.events = EventFactory()
        self.work = CassandraWork(views.session, kind="group-changes")

    @storage_boundary
    async def create_or_get_group(
        self, group: GroupDialog, *, command_id: UUID, intent: GroupCreationIntent
    ) -> GroupCreationAcceptance:
        task = PreparedChange(
            candidate=group,
            command_id=command_id,
            kind="create",
            intent=CREATION_INTENT.dump_json(intent).decode(),
            revision=0,
        )
        await self.work.enqueue(task.key, task.model_dump_json())
        accepted = await super().create_or_get_group(
            group, command_id=command_id, intent=intent
        )
        return replace(accepted, recovery_key=task.key)

    @storage_boundary
    async def complete_creation_projection(
        self, accepted: GroupCreationAcceptance
    ) -> None:
        await self._project_creation(accepted)
        if accepted.recovery_key is not None:
            await self.work.remove(accepted.recovery_key)

    async def _project_creation(self, accepted: GroupCreationAcceptance) -> None:
        result = accepted.result
        members = (result.owner_id, *sorted(set(result.members) - {result.owner_id}))

        async def publish(chunk: tuple[UUID, ...]) -> None:
            current = await self.get_by_id(result.id)
            if current is None:
                raise StorageUnavailableError("Accepted group missing")
            group = current.dialog
            recipients = tuple(user_id for user_id in chunk if user_id in group)
            await ensure_dialog_projections(self.views, group, recipients)
            await self._publish_lifecycle(
                result, recipients, "group.created", result.id, result.id
            )

        await self.publish_creation_in_batches(result.id, members, publish)

    async def _publish_lifecycle(
        self,
        result: GroupDialogDTO,
        recipients: tuple[UUID, ...],
        change: GroupLifecycleType,
        source_event_id: UUID,
        command_id: UUID,
    ) -> None:
        if self.outbox is not None:
            await self.outbox.save_messages(
                tuple(
                    self.events.create_group_lifecycle(
                        group=result,
                        target_user_id=user_id,
                        change_type=change,
                        source_event_id=source_event_id,
                        correlation_id=command_id,
                    )
                    for user_id in recipients
                )
            )

    @storage_boundary
    async def _commit_change(
        self,
        expected: GroupSnapshot,
        candidate: GroupDialog,
        command_id: UUID,
        kind: str,
        intent_json: str,
    ) -> bool:
        if await self._admission_head(candidate.id, expected.revision) is None:
            return False
        task = PreparedChange(
            candidate=candidate,
            command_id=command_id,
            kind=kind,
            intent=intent_json,
            revision=expected.revision,
        )
        await self.work.enqueue(task.key, task.model_dump_json())
        applied = await super()._commit_change(
            expected, candidate, command_id, kind, intent_json
        )
        await self._finish(task, task.key)
        return applied

    async def _finish(self, task: PreparedChange, work_key: str) -> None:
        dialog_id = task.candidate.id
        for _ in range(MAX_ATTEMPTS):
            head = await self.revision(dialog_id)
            if head is None:
                raise StorageUnavailableError("Accepted group missing")
            record = await self.working_command(dialog_id, task.command_id)
            working = record is not None
            if record is None:
                record = await self._archived(dialog_id, task.command_id)
            if record is None:
                break
            if record.command_kind == task.kind and record.intent == task.intent:
                result = GroupDialogDTO.model_validate_json(record.result)
                current = await self.get_by_id(dialog_id)
                if current is None:
                    raise StorageUnavailableError("Accepted group missing")
                await self._project_change(
                    task, result, current.dialog, tracked=working
                )
                if not working:
                    break
                if await self.archive_command(
                    dialog_id, head, "command:" + str(task.command_id), record
                ):
                    break
                continue
            break
        else:
            raise StorageUnavailableError("Group projection retirement is busy")
        await self.work.remove(work_key)

    async def _project_change(
        self,
        task: PreparedChange,
        result: GroupDialogDTO,
        current: GroupDialog,
        *,
        tracked: bool,
    ) -> None:
        observers = set(result.members)
        event: Literal[
            "group.members_changed", "group.renamed", "group.ownership_transferred"
        ]
        if task.kind == "membership":
            intent = MEMBERSHIP_INTENT.validate_json(task.intent)
            if intent.action == MembershipAction.ADD:
                if intent.user_id in current:
                    await self.views.ensure_for_user(intent.user_id, current)
            else:
                departure = (
                    GroupDepartureEvent.LEFT
                    if intent.action == MembershipAction.LEAVE
                    else GroupDepartureEvent.REMOVED
                )
                await self.views.ensure_removal_notice(
                    intent.user_id, current.id, task.command_id, departure
                )
                removal = RemovalNotice(
                    dialog_id=current.id,
                    command_id=task.command_id,
                    sequence=0,
                    event_type=departure,
                )
                await self._publish_lifecycle(
                    result,
                    (intent.user_id,),
                    "group.member_left"
                    if departure is GroupDepartureEvent.LEFT
                    else "group.member_removed",
                    removal.entry().event_id,
                    task.command_id,
                )
                observers.discard(intent.user_id)
            event = "group.members_changed"
        else:
            event = (
                "group.renamed"
                if task.kind == "metadata"
                else "group.ownership_transferred"
            )
        notice = GroupChangeNotice(
            dialog_id=current.id,
            command_id=task.command_id,
            sequence=0,
            event_type=event,
        )

        async def publish(chunk: tuple[UUID, ...]) -> None:
            recipients = tuple(uid for uid in chunk if uid in current)
            await asyncio.gather(
                *(self.views.journal.append(uid, notice) for uid in recipients)
            )
            await self._publish_lifecycle(
                result, recipients, event, notice.entry().event_id, task.command_id
            )

        await self.publish_in_batches(
            current.id,
            task.command_id,
            tuple(sorted(observers)),
            publish,
            tracked=tracked,
        )

    @storage_boundary
    async def repair_pending(self, limit: int) -> int:
        return await self.work.repair(limit, self._repair_task)

    async def _repair_task(self, item: WorkItem) -> None:
        task = PreparedChange.model_validate_json(item.payload)
        dialog_id = task.candidate.id
        key = item.row_key.removeprefix("task:")
        if task.kind == "create":
            accepted = await super().create_or_get_group(
                task.candidate,
                command_id=task.command_id,
                intent=CREATION_INTENT.validate_json(task.intent),
            )
            await self.complete_creation_projection(replace(accepted, recovery_key=key))
            return
        current = await self.get_by_id(dialog_id)
        if current is not None and current.revision == task.revision:
            await super()._commit_change(
                current, task.candidate, task.command_id, task.kind, task.intent
            )
        await self._finish(task, key)
