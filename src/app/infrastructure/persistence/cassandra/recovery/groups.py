"""Discover group projection work across restarts and fence each prepared mutation."""

import asyncio
from dataclasses import replace
from hashlib import sha256
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from pydantic import BaseModel

from app.application.commands.dialogues.projections import ensure_dialog_projections
from app.application.dto.groups import GroupDialogDTO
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
)
from app.infrastructure.persistence.cassandra.recovery.work import CassandraWork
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
    def __init__(self, views: CassandraMessageViews) -> None:
        super().__init__(views.session)
        self.views = views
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
        if accepted.recovery_key is not None:
            await self.work.remove(accepted.recovery_key)

    async def _project_creation(self, dialog_id: UUID) -> None:
        current = await self.get_by_id(dialog_id)
        if current is None:
            raise StorageUnavailableError("Accepted group missing")
        group = current.dialog
        members = (group.owner_id, *sorted(group.members - {group.owner_id}))
        await ensure_dialog_projections(self.views, group, members)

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
            await asyncio.gather(
                *(
                    self.views.journal.append(uid, notice)
                    for uid in chunk
                    if uid in current
                )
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
        tasks = await self.work.pending(limit=limit)
        for item in tasks:
            task = PreparedChange.model_validate_json(item.payload)
            dialog_id = task.candidate.id
            if task.kind == "create":
                await super().create_or_get_group(
                    task.candidate,
                    command_id=task.command_id,
                    intent=CREATION_INTENT.validate_json(task.intent),
                )
                await self._project_creation(dialog_id)
                await self.work.remove(item.row_key.removeprefix("task:"))
                continue
            current = await self.get_by_id(dialog_id)
            if current is not None and current.revision == task.revision:
                await super()._commit_change(
                    current, task.candidate, task.command_id, task.kind, task.intent
                )
            await self._finish(task, item.row_key.removeprefix("task:"))
        return len(tasks)
