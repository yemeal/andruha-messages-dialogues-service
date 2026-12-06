import asyncio
import json
from itertools import batched
from typing import TYPE_CHECKING
from uuid import UUID

from pydantic import BaseModel

from app.application.dto.receipts import ReceiptWatermarkDTO
from app.application.events.factory import EventFactory, message_event_for_recipient
from app.application.events.origin import CommandOrigin
from app.application.exceptions.commands import CommandIntentConflictError
from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.exceptions.groups import GroupReadConflictError
from app.application.ports.dto.outbox import OutboxMessage
from app.application.ports.persistence.models import GroupReceiptCommit, GroupSnapshot
from app.application.queries.limits import MAX_PAGE_SIZE
from app.domain.aggregates.message import Message
from app.domain.aggregates.receipt_watermark import ReceiptWatermark
from app.infrastructure.persistence.cassandra.driver.records import storage_boundary
from app.infrastructure.persistence.cassandra.driver.statements import (
    conditional_write,
    serial_read,
)
from app.infrastructure.persistence.cassandra.limits import (
    GROUP_READ_CONCURRENCY,
    RECEIPT_FANOUT_PAGES,
    WORK_CAPACITY,
)
from app.infrastructure.persistence.cassandra.projections.journal import ReceiptNotice
from app.infrastructure.persistence.cassandra.recovery.commands import (
    CommandWork,
    complete_command_projection,
    repair_commands,
)
from app.infrastructure.persistence.cassandra.recovery.receipt_commands import (
    NOOP_RESULT,
    KafkaReceiptOrigin,
    recover_receipt_result,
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
GROUP_RECEIPT_NOOP_KIND = "group_receipt_noop"
GROUP_RECEIPT_KINDS = (GROUP_RECEIPT_KIND, GROUP_RECEIPT_NOOP_KIND)


class _FanoutProgress(BaseModel):
    after: int
    remaining: frozenset[UUID]


class _GroupReceipt(BaseModel):
    watermark: ReceiptWatermarkDTO
    event_template: OutboxMessage
    through: int
    initial_progress: _FanoutProgress

    @property
    def short_range(self) -> bool:
        return (
            self.through - self.initial_progress.after
            <= RECEIPT_FANOUT_PAGES * MAX_PAGE_SIZE
        )


class _ProgressRow(BaseModel):
    revision: int
    payload: str | None


class _WorkingCommand(BaseModel):
    row_key: str
    command_kind: str
    revision: int
    result: str


class CassandraGroupReceipts:
    def __init__(
        self, messages: CassandraMessages, *, origin: CommandOrigin | None = None
    ) -> None:
        self._messages = messages
        self._session = messages.session
        self._journal = messages.views.groups
        self._watermarks = CassandraReceiptWatermarks(self._session)
        self._work = CassandraWork(self._session, kind="group-receipts")
        self._events = EventFactory()
        self._origin = origin

    @storage_boundary
    async def event_ids(
        self, dialog_id: UUID, origin: KafkaReceiptOrigin
    ) -> tuple[UUID, ...] | None:
        """Возвращает события фактических получателей принятого группового ACK."""

        def matches_legacy(intent: str, result: str) -> bool:
            if result == NOOP_RESULT:
                # У прежнего no-op в журнале сохранён только участник.
                if json.loads(intent) != str(origin.reader_id):
                    raise CommandIntentConflictError("Legacy receipt reader conflicts")
                return True
            record = _GroupReceipt.model_validate_json(result)
            return origin.matches_legacy_event(record.event_template, record.watermark)

        result = await recover_receipt_result(
            self._journal,
            dialog_id,
            origin,
            GROUP_RECEIPT_KINDS,
            self._finish,
            matches_legacy,
        )
        if result is None:
            return None
        if result == NOOP_RESULT:
            return ()
        record = _GroupReceipt.model_validate_json(result)
        event_ids: list[UUID] = []
        # Архив появляется после обхода диапазона и записи outbox всех авторов.
        for batch in batched(
            sorted(record.initial_progress.remaining),
            GROUP_READ_CONCURRENCY,
            strict=False,
        ):
            results = await asyncio.gather(
                *(
                    self._messages.outbox.get(
                        message_event_for_recipient(record.event_template, author).id
                    )
                    for author in batch
                )
            )
            event_ids.extend(event.id for event in results if event is not None)
        return tuple(event_ids)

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
        expected: GroupReceiptCommit,
        mutation: ReceiptWatermark | None,
        *,
        command_id: UUID,
    ) -> bool:
        dialog = expected.dialog
        origin = self._origin
        if expected.reader_id not in dialog:
            return False
        if mutation is None:
            if isinstance(origin, KafkaReceiptOrigin):
                return await self._accept_noop(
                    expected, origin.journal_id, origin.journal_intent
                )
            if origin is not None:
                return await self._accept_noop(
                    expected, origin.command_id, json.dumps(str(expected.reader_id))
                )
            if not await self._journal.confirm_revision(dialog.id, expected.revision):
                return False
            await self._complete_short_receipts(expected)
            return True
        fanout = expected.fanout
        if (
            fanout is None
            or not 0 <= fanout.after < fanout.through <= expected.last_position
            or mutation.dialog_id != dialog.id
            or mutation.user_id != expected.reader_id
        ):
            return False
        try:
            current = await self.get_receipt(
                dialog.id, mutation.user_id, at_revision=expected.revision
            )
        except GroupReadConflictError:
            return False

        if (current.version if current else 0) != expected.previous_version:
            return False
        if current is None:
            if mutation.version != 2:
                return False
        elif (
            mutation.id != current.id
            or mutation.version != current.version + 1
            or (current.read_through and not mutation.is_read(current.read_through))
            or (
                current.delivered_through
                and not mutation.is_delivered(current.delivered_through)
            )
        ):
            return False
        intent = mutation.model_dump_json()
        if isinstance(origin, KafkaReceiptOrigin):
            command_id = origin.journal_id
            intent = origin.journal_intent
        elif origin is not None:
            command_id = origin.command_id
        task = CommandWork(
            dialog_id=dialog.id, command_id=command_id, revision=expected.revision
        )
        record = _GroupReceipt(
            watermark=ReceiptWatermarkDTO.from_domain(mutation),
            event_template=self._events.create_group_receipt_watermark_advanced(
                mutation,
                correlation_id=origin.correlation_id if origin else command_id,
                causation_id=origin.command_id if origin else None,
            ),
            through=fanout.through,
            initial_progress=_FanoutProgress(
                after=fanout.after, remaining=fanout.eligible_authors
            ),
        )
        await self._work.enqueue(task.key, task.model_dump_json())
        applied = await self._journal.commit_command(
            dialog.id,
            expected.revision,
            command_id,
            GROUP_RECEIPT_KIND,
            intent,
            record.model_dump_json(),
            watermark=mutation,
            expected_watermark_version=current.version if current else 0,
        )
        finished = await self._finish(task)
        if applied and record.short_range and not finished:
            raise StorageUnavailableError("Receipt effects are pending")
        return applied

    async def _accept_noop(
        self, expected: GroupReceiptCommit, command_id: UUID, intent: str
    ) -> bool:
        await self._complete_short_receipts(expected)
        task = CommandWork(
            dialog_id=expected.dialog.id,
            command_id=command_id,
            revision=expected.revision,
        )
        await self._work.enqueue(task.key, task.model_dump_json())
        applied = await self._journal.commit_command(
            task.dialog_id,
            task.revision,
            task.command_id,
            GROUP_RECEIPT_NOOP_KIND,
            intent,
            NOOP_RESULT,
        )
        await self._finish(task)
        return applied

    async def _complete_short_receipts(self, expected: GroupReceiptCommit) -> None:
        dialog_id = expected.dialog.id
        head = await self._journal.revision(dialog_id)
        if head is not None and not head.pending_count:
            return
        page = await self._session.execute(
            serial_read(
                "SELECT row_key, command_kind, revision, result FROM canonical_rows "
                "WHERE dialog_id=%s AND row_key >= 'command:' AND row_key < 'command;' LIMIT %s",
                partition=dialog_id,
            ),
            (dialog_id, WORK_CAPACITY),
        )
        for value in page.current_rows:
            row = _WorkingCommand.model_validate(value, from_attributes=True)
            if row.command_kind != GROUP_RECEIPT_KIND:
                continue
            receipt = _GroupReceipt.model_validate_json(row.result)
            if (
                receipt.watermark.user_id != expected.reader_id
                or receipt.watermark.version > expected.previous_version
                or not receipt.short_range
            ):
                continue
            task = CommandWork(
                dialog_id=dialog_id,
                command_id=UUID(row.row_key.removeprefix("command:")),
                revision=row.revision - 1,
            )
            if not await self._finish(task):
                raise StorageUnavailableError("Receipt effects are pending")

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
            authors = progress.remaining.intersection(
                await self._messages.views.authors.read(
                    task.dialog_id, after=progress.after, through=through
                )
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
            await self._messages.outbox.save_messages(events)

    async def _finish(self, task: CommandWork) -> bool:
        async def project(result: str) -> bool:
            if result == NOOP_RESULT:
                return True
            return await self._project(task, _GroupReceipt.model_validate_json(result))

        return await complete_command_projection(
            self._journal, self._work, task, GROUP_RECEIPT_KINDS, project
        )

    @storage_boundary
    async def repair_pending(self, limit: int) -> int:
        return await repair_commands(self._work, limit, self._finish)
