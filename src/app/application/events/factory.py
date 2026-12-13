from collections.abc import Callable
from datetime import datetime
from typing import Literal
from uuid import UUID, uuid5, uuid7

from app.application.dto.groups import GroupDialogDTO
from app.application.dto.messages import attachment_snapshots
from app.application.events.models import (
    AttachmentSnapshotDTO,
    EventEnvelope,
    GroupLifecyclePayload,
    GroupLifecycleType,
    GroupReceiptWatermarkAdvancedPayload,
    MessageChangePayload,
    MessageCreatedPayload,
    MessagePersistedPayload,
    MessageRejectedPayload,
    MessageSnapshotDTO,
    ReceiptCheckpointPayload,
    ReceiptWatermarkAdvancedPayload,
)
from app.application.ports.dto.outbox import OutboxKind, OutboxMessage, OutboxStatus
from app.domain.aggregates.message import Message
from app.domain.aggregates.receipt_watermark import ReceiptWatermark
from app.domain.clock import utc_now


def message_event_for_recipient(
    template: OutboxMessage, user_id: UUID
) -> OutboxMessage:
    event_id = uuid5(template.id, str(user_id))
    payload = template.payload | {
        "eventId": str(event_id),
        "payload": template.payload["payload"] | {"targetUserId": str(user_id)},
    }
    return template.model_copy(
        update={"id": event_id, "key": str(user_id), "payload": payload}
    )


class EventFactory:
    """Формирует события для исходящей очереди по межсервисным контрактам Andruha."""

    def __init__(
        self,
        clock: Callable[[], datetime] = utc_now,
        ids: Callable[[], UUID] = uuid7,
        producer: str = "andruha-messages-dialogues-service",
        topic: str = "messaging.events.v1",
    ) -> None:
        self._clock = clock
        self._ids = ids
        self._producer = producer
        self._topic = topic

    def create_message_persisted(
        self,
        *,
        message: Message,
        correlation_id: UUID,
        causation_id: UUID | None = None,
        attachments: tuple[AttachmentSnapshotDTO, ...] = (),
        occurred_at: datetime | None = None,
    ) -> OutboxMessage:
        now = occurred_at or self._clock()
        msg_snapshot = MessageSnapshotDTO(
            message_id=message.id,
            dialog_id=message.dialog_id,
            sender_id=message.sender_id,
            sent_at=message.created_at,
            text=message.text_value,
            attachments=attachments or attachment_snapshots(message),
        )
        payload = MessagePersistedPayload(
            target_user_id=message.sender_id,
            client_message_id=message.client_message_id.value,
            message=msg_snapshot,
        )
        envelope = EventEnvelope(
            event_id=self._ids(),
            event_type="message.persisted.v1",
            schema_version=1,
            occurred_at=now,
            producer=self._producer,
            correlation_id=correlation_id,
            causation_id=causation_id,
            payload=payload,
        )
        return OutboxMessage(
            id=envelope.event_id,
            kind=OutboxKind.EVENT,
            topic=self._topic,
            key=str(message.sender_id),
            type="message.persisted.v1",
            payload=envelope.model_dump(mode="json", by_alias=True),
            status=OutboxStatus.PENDING,
            created_at=now,
            available_at=now,
        )

    def create_message_created_batch(
        self,
        *,
        message: Message,
        recipient_ids: tuple[UUID, ...],
        correlation_id: UUID,
        causation_id: UUID | None = None,
        attachments: tuple[AttachmentSnapshotDTO, ...] = (),
        occurred_at: datetime | None = None,
    ) -> tuple[OutboxMessage, ...]:
        now = occurred_at or self._clock()
        msg_snapshot = MessageSnapshotDTO(
            message_id=message.id,
            dialog_id=message.dialog_id,
            sender_id=message.sender_id,
            sent_at=message.created_at,
            text=message.text_value,
            attachments=attachments or attachment_snapshots(message),
        )
        events: list[OutboxMessage] = []
        for recipient_id in recipient_ids:
            payload = MessageCreatedPayload(
                target_user_id=recipient_id,
                message=msg_snapshot,
            )
            envelope = EventEnvelope(
                event_id=self._ids(),
                event_type="message.created.v1",
                schema_version=1,
                occurred_at=now,
                producer=self._producer,
                correlation_id=correlation_id,
                causation_id=causation_id,
                payload=payload,
            )
            events.append(
                OutboxMessage(
                    id=envelope.event_id,
                    kind=OutboxKind.EVENT,
                    topic=self._topic,
                    key=str(recipient_id),
                    type="message.created.v1",
                    payload=envelope.model_dump(mode="json", by_alias=True),
                    status=OutboxStatus.PENDING,
                    created_at=now,
                    available_at=now,
                )
            )
        return tuple(events)

    def create_message_change(
        self, *, message: Message, target_user_id: UUID, correlation_id: UUID
    ) -> OutboxMessage:
        occurred_at = message.updated_at
        if occurred_at is None:
            raise ValueError("Message change requires an update timestamp")
        event_type = "message.deleted.v1" if message.is_deleted else "message.edited.v1"
        envelope = EventEnvelope(
            event_id=self._ids(),
            event_type=event_type,
            schema_version=1,
            occurred_at=occurred_at,
            producer=self._producer,
            correlation_id=correlation_id,
            payload=MessageChangePayload(
                target_user_id=target_user_id,
                dialog_id=message.dialog_id,
                message_id=message.id,
                position=message.position.value,
                version=message.version,
                is_deleted=message.is_deleted,
            ),
        )
        return OutboxMessage(
            id=envelope.event_id,
            kind=OutboxKind.EVENT,
            topic=self._topic,
            key=str(target_user_id),
            type=event_type,
            payload=envelope.model_dump(mode="json", by_alias=True),
            created_at=occurred_at,
            available_at=occurred_at,
        )

    def create_group_lifecycle(
        self,
        *,
        group: GroupDialogDTO,
        target_user_id: UUID,
        change_type: GroupLifecycleType,
        source_event_id: UUID,
        correlation_id: UUID,
    ) -> OutboxMessage:
        """Создаёт адресный сигнал синхронизации версии группы."""
        occurred_at = group.updated_at or group.created_at
        envelope = EventEnvelope(
            event_id=uuid5(source_event_id, str(target_user_id)),
            event_type="group.lifecycle.v1",
            occurred_at=occurred_at,
            producer=self._producer,
            correlation_id=correlation_id,
            payload=GroupLifecyclePayload(
                target_user_id=target_user_id,
                dialog_id=group.id,
                group_version=group.version,
                change_type=change_type,
            ),
        )
        return OutboxMessage(
            id=envelope.event_id,
            kind=OutboxKind.EVENT,
            topic=self._topic,
            key=str(target_user_id),
            type=envelope.event_type,
            payload=envelope.model_dump(mode="json", by_alias=True),
            created_at=occurred_at,
            available_at=occurred_at,
        )

    def create_receipt_watermark_advanced(
        self,
        *,
        dialog_id: UUID,
        target_user_id: UUID,
        kind: Literal["DELIVERED", "READ"],
        through_message_id: UUID,
        through_message_time: datetime,
        status_version: int,
        correlation_id: UUID,
        causation_id: UUID | None = None,
        occurred_at: datetime | None = None,
    ) -> OutboxMessage:
        now = occurred_at or self._clock()
        payload = ReceiptWatermarkAdvancedPayload(
            target_user_id=target_user_id,
            dialog_id=dialog_id,
            kind=kind,
            through_message_id=through_message_id,
            through_message_time=through_message_time,
            status_version=status_version,
        )
        envelope = EventEnvelope(
            event_id=self._ids(),
            event_type="receipt.watermark_advanced.v1",
            schema_version=1,
            occurred_at=now,
            producer=self._producer,
            correlation_id=correlation_id,
            causation_id=causation_id,
            payload=payload,
        )
        return OutboxMessage(
            id=envelope.event_id,
            kind=OutboxKind.EVENT,
            topic=self._topic,
            key=str(target_user_id),
            type="receipt.watermark_advanced.v1",
            payload=envelope.model_dump(mode="json", by_alias=True),
            status=OutboxStatus.PENDING,
            created_at=now,
            available_at=now,
        )

    def create_group_receipt_watermark_advanced(
        self,
        watermark: ReceiptWatermark,
        *,
        correlation_id: UUID,
        causation_id: UUID | None = None,
    ) -> OutboxMessage:
        delivered = watermark.delivered_through
        if delivered is None:
            raise ValueError("An advanced receipt must include delivery")
        read = watermark.read_through
        occurred_at = watermark.updated_at or self._clock()
        payload = GroupReceiptWatermarkAdvancedPayload(
            target_user_id=watermark.user_id,
            reader_id=watermark.user_id,
            dialog_id=watermark.dialog_id,
            status_version=watermark.version,
            delivered_through=ReceiptCheckpointPayload(
                message_id=delivered.message_id, position=delivered.position.value
            ),
            read_through=ReceiptCheckpointPayload(
                message_id=read.message_id, position=read.position.value
            )
            if read is not None
            else None,
        )
        envelope = EventEnvelope(
            event_id=self._ids(),
            event_type="receipt.watermark_advanced.v2",
            schema_version=2,
            occurred_at=occurred_at,
            producer=self._producer,
            correlation_id=correlation_id,
            causation_id=causation_id,
            payload=payload,
        )
        return OutboxMessage(
            id=envelope.event_id,
            kind=OutboxKind.EVENT,
            topic=self._topic,
            key=str(payload.target_user_id),
            type=envelope.event_type,
            payload=envelope.model_dump(mode="json", by_alias=True),
            status=OutboxStatus.PENDING,
            created_at=occurred_at,
            available_at=occurred_at,
        )

    def create_message_rejected(
        self,
        *,
        target_user_id: UUID,
        client_message_id: UUID,
        dialog_id: UUID,
        code: str,
        correlation_id: UUID,
        causation_id: UUID | None = None,
        occurred_at: datetime | None = None,
    ) -> OutboxMessage:
        now = occurred_at or self._clock()
        payload = MessageRejectedPayload(
            target_user_id=target_user_id,
            client_message_id=client_message_id,
            dialog_id=dialog_id,
            code=code,
        )
        envelope = EventEnvelope(
            event_id=self._ids(),
            event_type="message.rejected.v1",
            schema_version=1,
            occurred_at=now,
            producer=self._producer,
            correlation_id=correlation_id,
            causation_id=causation_id,
            payload=payload,
        )
        return OutboxMessage(
            id=envelope.event_id,
            kind=OutboxKind.EVENT,
            topic=self._topic,
            key=str(target_user_id),
            type="message.rejected.v1",
            payload=envelope.model_dump(mode="json", by_alias=True),
            status=OutboxStatus.PENDING,
            created_at=now,
            available_at=now,
        )
