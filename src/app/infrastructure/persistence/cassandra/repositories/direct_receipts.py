from json import dumps
from uuid import UUID, uuid7

from pydantic import BaseModel

from app.application.dto.receipts import ReceiptWatermarkDTO
from app.application.events.factory import EventFactory
from app.application.events.origin import CommandOrigin
from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.ports.dto.outbox import OutboxMessage
from app.domain.aggregates.direct_dialog import DirectDialog
from app.domain.aggregates.receipt_watermark import ReceiptWatermark
from app.infrastructure.persistence.cassandra.driver.records import (
    PayloadRow,
    storage_boundary,
)
from app.infrastructure.persistence.cassandra.driver.statements import serial_read
from app.infrastructure.persistence.cassandra.projections.journal import ReceiptNotice
from app.infrastructure.persistence.cassandra.projections.views import (
    CassandraMessageViews,
)
from app.infrastructure.persistence.cassandra.recovery.commands import (
    CommandWork,
    complete_command_projection,
    repair_commands,
)
from app.infrastructure.persistence.cassandra.recovery.outbox import CassandraOutbox
from app.infrastructure.persistence.cassandra.recovery.receipt_commands import (
    NOOP_RESULT,
    KafkaReceiptOrigin,
    recover_receipt_result,
)
from app.infrastructure.persistence.cassandra.recovery.work import CassandraWork
from app.infrastructure.persistence.cassandra.repositories.group_commands import (
    watermark_key,
)

RECEIPT_KIND = "receipt"
RECEIPT_NOOP_KIND = "receipt_noop"
RECEIPT_KINDS = (RECEIPT_KIND, RECEIPT_NOOP_KIND)


class _WatermarkRow(PayloadRow):
    result: UUID


class _ReceiptAcceptance(BaseModel):
    event: OutboxMessage
    watermark: ReceiptWatermarkDTO


class CassandraDirectReceipts:
    def __init__(
        self,
        views: CassandraMessageViews,
        outbox: CassandraOutbox,
        *,
        origin: CommandOrigin | None = None,
    ) -> None:
        self._session = views.session
        self._journal = views.groups
        self._sync = views.journal
        self._work = CassandraWork(self._session, kind="direct-receipts")
        self._outbox = outbox
        self._events = EventFactory()
        self._origin = origin

    @storage_boundary
    async def event_ids(
        self, dialog_id: UUID, origin: KafkaReceiptOrigin
    ) -> tuple[UUID, ...] | None:
        """Возвращает событие принятого Direct ACK после восстановления проекций."""

        def matches_legacy(_intent: str, result: str) -> bool:
            if result == NOOP_RESULT:
                return False
            record = _ReceiptAcceptance.model_validate_json(result)
            return origin.matches_legacy_event(record.event, record.watermark)

        result = await recover_receipt_result(
            self._journal,
            dialog_id,
            origin,
            RECEIPT_KINDS,
            self._finish,
            matches_legacy,
        )
        if result is None:
            return None
        if result == NOOP_RESULT:
            return ()
        return (_ReceiptAcceptance.model_validate_json(result).event.id,)

    @storage_boundary
    async def accept_noop(self, dialog_id: UUID, origin: KafkaReceiptOrigin) -> None:
        """Сохраняет подтверждённую команду Kafka, не меняющую границу."""
        snapshot = await self._journal.get_dialog_snapshot(dialog_id)
        if snapshot is None or not isinstance(snapshot.dialog, DirectDialog):
            raise StorageUnavailableError("Direct dialog is missing")
        task = CommandWork(
            dialog_id=dialog_id,
            command_id=origin.journal_id,
            revision=snapshot.revision,
        )
        await self._work.enqueue(task.key, task.model_dump_json())
        await self._journal.commit_command(
            dialog_id,
            task.revision,
            task.command_id,
            RECEIPT_NOOP_KIND,
            origin.journal_intent,
            NOOP_RESULT,
        )
        await self._finish(task)

    async def _read_watermark(
        self, dialog_id: UUID, user_id: UUID
    ) -> tuple[ReceiptWatermark, UUID] | None:
        page = await self._session.execute(
            serial_read(
                "SELECT payload, result FROM canonical_rows WHERE dialog_id=%s AND row_key=%s",
                partition=dialog_id,
            ),
            (dialog_id, watermark_key(user_id)),
        )
        row = page.one()
        if row is None:
            return None
        saved = _WatermarkRow.model_validate(row, from_attributes=True)
        return ReceiptWatermark.model_validate_json(saved.payload), saved.result

    @storage_boundary
    async def get_watermark(
        self, dialog_id: UUID, user_id: UUID
    ) -> ReceiptWatermark | None:
        saved = await self._read_watermark(dialog_id, user_id)
        return saved[0] if saved is not None else None

    @storage_boundary
    async def complete_projection(
        self, dialog_id: UUID, user_id: UUID, version: int
    ) -> None:
        """Завершает эффекты принятой версии после проверки новой команды."""
        saved = await self._read_watermark(dialog_id, user_id)
        if saved is None or saved[0].version != version:
            return
        _, command_id = saved
        pending = await self._journal.working_command(dialog_id, command_id)
        if pending is not None:
            await self._finish(
                CommandWork(
                    dialog_id=dialog_id,
                    command_id=command_id,
                    revision=pending.revision - 1,
                )
            )

    @storage_boundary
    async def save_watermark(
        self, watermark: ReceiptWatermark, *, expected_version: int
    ) -> bool:
        dialog_id, reader = watermark.dialog_id, watermark.user_id
        snapshot = await self._journal.get_dialog_snapshot(dialog_id)
        if snapshot is None or not isinstance(snapshot.dialog, DirectDialog):
            raise StorageUnavailableError("Direct dialog is missing")

        previous = await self._read_watermark(dialog_id, reader)
        current = previous[0] if previous is not None else None
        if (current.version if current is not None else 0) != expected_version:
            return False
        advanced_read = watermark.read_through is not None and (
            current is None or watermark.read_through != current.read_through
        )
        checkpoint = (
            watermark.read_through if advanced_read else watermark.delivered_through
        )
        if checkpoint is None:
            raise StorageUnavailableError("Receipt checkpoint is missing")

        origin = self._origin
        journal_id = origin.command_id if origin is not None else uuid7()
        intent = dumps({"readerId": str(reader), "statusVersion": watermark.version})
        if isinstance(origin, KafkaReceiptOrigin):
            journal_id = origin.journal_id
            intent = origin.journal_intent
        task = CommandWork(
            dialog_id=dialog_id,
            command_id=journal_id,
            revision=snapshot.revision,
        )
        event = self._events.create_receipt_watermark_advanced(
            dialog_id=dialog_id,
            target_user_id=snapshot.dialog.peer_of(reader),
            kind="READ" if advanced_read else "DELIVERED",
            through_message_id=checkpoint.message_id,
            through_message_time=checkpoint.timestamp,
            status_version=watermark.version,
            correlation_id=origin.correlation_id if origin else task.command_id,
            causation_id=origin.command_id if origin else None,
            occurred_at=watermark.updated_at,
        )
        await self._work.enqueue(task.key, task.model_dump_json())
        applied = await self._journal.commit_command(
            dialog_id,
            task.revision,
            task.command_id,
            RECEIPT_KIND,
            intent,
            _ReceiptAcceptance(
                event=event, watermark=ReceiptWatermarkDTO.from_domain(watermark)
            ).model_dump_json(),
            watermark=watermark,
            expected_watermark_version=expected_version,
        )
        await self._finish(task)
        return applied

    async def _publish(self, result: str) -> None:
        if result == NOOP_RESULT:
            return
        record = _ReceiptAcceptance.model_validate_json(result)
        event = record.event
        # Уведомление v1 можно читать из outbox сразу после сохранения полного снимка.
        await self._sync.append(
            UUID(event.key),
            ReceiptNotice(
                event_id=event.id, event_type=event.type, receipt=record.watermark
            ),
        )
        await self._outbox.save_messages((event,))

    async def _finish(self, task: CommandWork) -> None:
        await complete_command_projection(
            self._journal, self._work, task, RECEIPT_KINDS, self._publish
        )

    @storage_boundary
    async def repair_pending(self, limit: int) -> int:
        return await repair_commands(self._work, limit, self._finish)
