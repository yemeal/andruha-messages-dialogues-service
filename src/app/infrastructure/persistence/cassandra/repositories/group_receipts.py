import asyncio
from itertools import batched
from typing import TYPE_CHECKING
from uuid import UUID

from pydantic import BaseModel

from app.application.dto.receipts import ReceiptWatermarkDTO
from app.application.events.factory import EventFactory, message_event_for_recipient
from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.exceptions.groups import GroupReadConflictError
from app.application.ports.dto.outbox import OutboxMessage
from app.application.ports.persistence.models import GroupSnapshot
from app.application.queries.limits import MAX_PAGE_SIZE
from app.domain.aggregates.message import Message
from app.domain.aggregates.receipt_watermark import ReceiptWatermark
from app.domain.value_objects.message_checkpoint import MessageCheckpoint
from app.infrastructure.persistence.cassandra.driver.records import storage_boundary
from app.infrastructure.persistence.cassandra.driver.statements import (
    conditional_write,
    serial_read,
)
from app.infrastructure.persistence.cassandra.limits import (
    GROUP_READ_CONCURRENCY,
    RECEIPT_FANOUT_PAGES,
)
from app.infrastructure.persistence.cassandra.projections.journal import ReceiptNotice
from app.infrastructure.persistence.cassandra.recovery.commands import (
    CommandWork,
    complete_command_projection,
)
from app.infrastructure.persistence.cassandra.recovery.work import CassandraWork
from app.infrastructure.persistence.cassandra.repositories.receipt_watermarks import (
    CassandraReceiptWatermarks,
)

if TYPE_CHECKING:
    from app.infrastructure.persistence.cassandra.repositories.messages import (
        CassandraMessages,
    )

GROUP_RECEIPT_KIND = "group_receipt"


class _FanoutProgress(BaseModel):
    after: int
    remaining: frozenset[UUID]


class _GroupReceipt(BaseModel):
    watermark: ReceiptWatermarkDTO
    event_template: OutboxMessage
    through: int
    initial_progress: _FanoutProgress


class _ProgressRow(BaseModel):
    revision: int
    payload: str | None


def _position(checkpoint: MessageCheckpoint | None) -> int:
    return checkpoint.position.value if checkpoint is not None else 0


class CassandraGroupReceipts:
    def __init__(self, messages: CassandraMessages) -> None:
        self._messages = messages
        self._session = messages.session
        self._journal = messages.views.groups
        self._watermarks = CassandraReceiptWatermarks(self._session)
        self._work = CassandraWork(self._session, kind="group-receipts")
        self._events = EventFactory()

    async def get_by_id(self, dialog_id: UUID) -> GroupSnapshot | None:
        return await self._journal.get_by_id(dialog_id)

    async def get_message(
        self, dialog_id: UUID, message_id: UUID, *, at_revision: int
    ) -> Message | None:
        return await self._messages.get_message_by_id(
            dialog_id, message_id, at_revision=at_revision
        )

    async def get_receipt(
        self, dialog_id: UUID, user_id: UUID, *, at_revision: int
    ) -> ReceiptWatermark | None:
        return await self._watermarks.at_revision(dialog_id, user_id, at_revision)

    @storage_boundary
    async def try_commit(
        self,
        expected: GroupSnapshot,
        mutation: ReceiptWatermark | None,
        *,
        command_id: UUID,
    ) -> bool:
        dialog = expected.dialog
        if mutation is None:
            return await self._journal.confirm_revision(dialog.id, expected.revision)
        if mutation.dialog_id != dialog.id or mutation.user_id not in dialog:
            return False
        try:
            current = await self.get_receipt(
                dialog.id, mutation.user_id, at_revision=expected.revision
            )
        except GroupReadConflictError:
            return False

        previous_read = _position(current.read_through) if current else 0
        previous_delivery = _position(current.delivered_through) if current else 0
        read = _position(mutation.read_through)
        delivery = _position(mutation.delivered_through)
        if current is None:
            if mutation.version != 2:
                return False
        elif (
            mutation.id != current.id
            or mutation.version != current.version + 1
            or read < previous_read
            or delivery < previous_delivery
        ):
            return False
        after, through = (
            (previous_read, read)
            if read > previous_read
            else (previous_delivery, delivery)
        )
        if not after < through <= expected.last_position:
            return False

        task = CommandWork(
            dialog_id=dialog.id, command_id=command_id, revision=expected.revision
        )
        record = _GroupReceipt(
            watermark=ReceiptWatermarkDTO.from_domain(mutation),
            event_template=self._events.create_group_receipt_watermark_advanced(
                mutation, correlation_id=command_id
            ),
            through=through,
            initial_progress=_FanoutProgress(
                after=after, remaining=dialog.members - {mutation.user_id}
            ),
        )
        await self._work.enqueue(task.key, task.model_dump_json())
        applied = await self._journal.commit_command(
            dialog.id,
            expected.revision,
            command_id,
            GROUP_RECEIPT_KIND,
            mutation.model_dump_json(),
            record.model_dump_json(),
            watermark=mutation,
            expected_watermark_version=current.version if current else 0,
        )
        await self._finish(task)
        return applied

    async def _project(self, task: CommandWork, record: _GroupReceipt) -> bool:
        key = "command:" + str(task.command_id)
        for _ in range(RECEIPT_FANOUT_PAGES):
            page = await self._session.execute(
                serial_read(
                    "SELECT revision, payload FROM canonical_rows "
                    "WHERE dialog_id=%s AND row_key=%s",
                    partition=task.dialog_id,
                ),
                (task.dialog_id, key),
            )
            if (row := page.one()) is None:
                return True
            stored = _ProgressRow.model_validate(row, from_attributes=True)
            progress = (
                _FanoutProgress.model_validate_json(stored.payload)
                if stored.payload is not None
                else record.initial_progress
            )
            if progress.after >= record.through or not progress.remaining:
                return True
            through = min(record.through, progress.after + MAX_PAGE_SIZE)
            messages, _ = await self._messages.history(
                task.dialog_id,
                after=progress.after,
                through=through,
                limit=MAX_PAGE_SIZE,
            )
            if len(messages) != through - progress.after:
                raise StorageUnavailableError("Receipt coverage is incomplete")
            authors = progress.remaining.intersection(
                message.sender_id for message in messages
            )
            await self._publish(record, authors)
            updated = _FanoutProgress(
                after=through, remaining=progress.remaining - authors
            )
            written = await self._session.execute(
                conditional_write(
                    "UPDATE canonical_rows SET payload=%s WHERE dialog_id=%s "
                    "AND row_key=%s IF revision=%s AND payload=%s",
                    partition=task.dialog_id,
                ),
                (
                    updated.model_dump_json(),
                    task.dialog_id,
                    key,
                    stored.revision,
                    stored.payload,
                ),
            )
            if written.was_applied and (
                through >= record.through or not updated.remaining
            ):
                return True
        return False

    async def _publish(self, record: _GroupReceipt, authors: frozenset[UUID]) -> None:
        for batch in batched(sorted(authors), GROUP_READ_CONCURRENCY, strict=False):
            events = tuple(
                message_event_for_recipient(record.event_template, author)
                for author in batch
            )
            await self._messages.outbox.save_messages(events)
            await asyncio.gather(
                *(
                    self._messages.views.journal.append(
                        UUID(event.key),
                        ReceiptNotice(
                            event_id=event.id,
                            event_type=event.type,
                            receipt=record.watermark,
                            group_scoped=True,
                        ),
                    )
                    for event in events
                )
            )

    async def _finish(self, task: CommandWork) -> None:
        await complete_command_projection(
            self._journal,
            self._work,
            task,
            (GROUP_RECEIPT_KIND,),
            lambda result: self._project(
                task, _GroupReceipt.model_validate_json(result)
            ),
        )

    @storage_boundary
    async def repair_pending(self, limit: int) -> int:
        tasks = await self._work.pending(limit=limit)
        for item in tasks:
            await self._finish(CommandWork.model_validate_json(item.payload))
        return len(tasks)
