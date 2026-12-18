import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import UTC
from hashlib import sha256
from itertools import batched
from uuid import UUID

from app.application.commands.groups.advance_receipt.command import ReceiptKind
from app.application.commands.messaging.advance_receipt_facade import (
    AdvanceReceiptFacadeCommand,
)
from app.application.commands.messaging.send_message_facade import (
    SendMessageFacadeCommand,
)
from app.application.dto.sync import SendRejectionDTO
from app.application.events.factory import EventFactory
from app.application.events.origin import CommandOrigin
from app.application.exceptions.commands import CommandIntentConflictError
from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.exceptions.dialogues import ReceiptsNotSupportedError
from app.application.exceptions.groups import (
    DialogNotFoundError,
    MessageNotFoundError,
    MessageSendConflictError,
)
from app.application.ports.dto.outbox import OutboxStatus
from app.application.ports.objects.attachments import (
    AttachmentVerifierProtocol,
    ObjectNotUsableError,
)
from app.application.ports.persistence.repositories.dialog_lookup import DialogKind
from app.domain.exceptions.dialogues import NotDialogParticipantError
from app.domain.exceptions.messages import (
    EmptyMessageContentError,
    InvalidMessageAttachmentsError,
    InvalidMessageTextError,
)
from app.domain.exceptions.receipts import NotIncomingMessageError
from app.domain.value_objects.client_message_id import ClientMessageId
from app.domain.value_objects.message_content import MessageContent
from app.domain.value_objects.message_send_key import MessageSendKey
from app.infrastructure.bootstrap.messaging import (
    AttachmentsDisabledError,
    MessageWrites,
)
from app.infrastructure.messaging.kafka_commands import (
    CommandEnvelope,
    ReceiptEnvelope,
    SendEnvelope,
)
from app.infrastructure.persistence.cassandra.driver.async_session import (
    AsyncCassandraSession,
)
from app.infrastructure.persistence.cassandra.driver.records import storage_boundary
from app.infrastructure.persistence.cassandra.projections.journal import (
    SendRejectionNotice,
    UserProjectionJournal,
)
from app.infrastructure.persistence.cassandra.recovery.outbox import CassandraOutbox
from app.infrastructure.persistence.cassandra.recovery.receipt_commands import (
    KafkaReceiptOrigin,
)
from app.infrastructure.persistence.cassandra.repositories.command_rejections import (
    CassandraCommandRejections,
    CommandRejection,
)

OUTBOX_READ_BATCH = 16
OUTBOX_ACK_TIMEOUT_SECONDS = 5
OUTBOX_ACK_POLL_SECONDS = 0.2
PERMANENT_SEND_ERRORS = (
    AttachmentsDisabledError,
    ObjectNotUsableError,
    DialogNotFoundError,
    NotDialogParticipantError,
    MessageSendConflictError,
    EmptyMessageContentError,
    InvalidMessageAttachmentsError,
    InvalidMessageTextError,
)
PERMANENT_RECEIPT_ERRORS = (
    DialogNotFoundError,
    NotDialogParticipantError,
    MessageNotFoundError,
    NotIncomingMessageError,
    ReceiptsNotSupportedError,
)


class CassandraCommandExecution:
    """Применяет команды Kafka через общие сценарии и ждёт ACK их событий."""

    def __init__(
        self,
        session: AsyncCassandraSession,
        *,
        receipt_writes_enabled: bool = True,
        send_rejection_sync_enabled: bool = True,
        publish_result: Callable[[UUID], Awaitable[bool]] | None = None,
        attachments: AttachmentVerifierProtocol | None = None,
    ) -> None:
        self._session = session
        self._receipt_writes_enabled = receipt_writes_enabled
        self._send_rejection_sync_enabled = send_rejection_sync_enabled
        self._publish_result = publish_result
        self._attachments = attachments
        self._rejections = CassandraCommandRejections(session)
        self._outbox = CassandraOutbox(session)
        self._journal = UserProjectionJournal(session)
        self._events = EventFactory()

    async def validate_schema(self) -> None:
        await MessageWrites(self._session).validate_schema(require_command_origin=True)
        await self._rejections.get(UUID(int=0))

    async def __call__(self, command: CommandEnvelope) -> None:
        if isinstance(command, ReceiptEnvelope) and not self._receipt_writes_enabled:
            raise StorageUnavailableError("Receipt writes are disabled")
        fingerprint = sha256(
            json.dumps(command.model_dump(mode="json"), sort_keys=True).encode()
        ).hexdigest()
        rejected = await self._rejections.get(command.command_id)
        if rejected is not None:
            await self._confirm_rejection(command, rejected, fingerprint)
            return
        if isinstance(command, SendEnvelope):
            origin = CommandOrigin(
                command_id=command.command_id, correlation_id=command.correlation_id
            )
            await self._send(
                MessageWrites(
                    self._session, origin=origin, attachments=self._attachments
                ),
                command,
                fingerprint,
            )
            return

        receipt_origin = KafkaReceiptOrigin(
            command_id=command.command_id,
            correlation_id=command.correlation_id,
            intent_hash=fingerprint,
            reader_id=command.payload.user_id,
            kind=command.payload.kind,
            through_message_id=command.payload.through_message_id,
        )
        await self._receipt(
            MessageWrites(self._session, origin=receipt_origin), command, receipt_origin
        )

    async def _send(
        self, writes: MessageWrites, command: SendEnvelope, fingerprint: str
    ) -> None:
        payload = command.payload
        key = MessageSendKey(
            sender_id=payload.user_id,
            client_message_id=ClientMessageId.from_uuid(payload.client_message_id),
        )
        content: MessageContent | None = None
        try:
            content = MessageContent.from_parts(
                text=payload.text, attachments=tuple(payload.attachment_ids)
            )
            event_ids = await writes.messages.recover_send_event_ids(
                payload.dialog_id, key, content
            )
            if event_ids is None:
                await writes.send_message(
                    SendMessageFacadeCommand(
                        dialog_id=payload.dialog_id,
                        actor_id=payload.user_id,
                        client_message_id=payload.client_message_id,
                        text=payload.text,
                        attachment_ids=tuple(payload.attachment_ids),
                    )
                )
                event_ids = await writes.messages.send_event_ids(payload.dialog_id, key)
        except PERMANENT_SEND_ERRORS as error:
            code = "message.invalid_content"
            if isinstance(error, (DialogNotFoundError, NotDialogParticipantError)):
                code = "dialog.not_found"
                if content is not None:
                    # Отдельная HTTP-попытка могла сохраниться до исключения автора.
                    try:
                        accepted = await writes.messages.recover_send_event_ids(
                            payload.dialog_id, key, content
                        )
                    except MessageSendConflictError:
                        accepted = None
                    if accepted is not None:
                        await self._wait_for_ack(accepted)
                        return
            elif isinstance(error, MessageSendConflictError):
                code = "message.send_conflict"
            rejected = await self._rejections.put_once(
                command.command_id,
                CommandRejection(
                    intent_hash=fingerprint,
                    code=code,
                    event=self._events.create_message_rejected(
                        target_user_id=payload.user_id,
                        client_message_id=payload.client_message_id,
                        dialog_id=payload.dialog_id,
                        code=code,
                        correlation_id=command.correlation_id,
                        causation_id=command.command_id,
                        occurred_at=command.issued_at.astimezone(UTC),
                    ),
                ),
            )
            await self._confirm_rejection(command, rejected, fingerprint)
            return
        await self._wait_for_ack(event_ids)

    async def _receipt(
        self,
        writes: MessageWrites,
        command: ReceiptEnvelope,
        origin: KafkaReceiptOrigin,
    ) -> None:
        payload = command.payload
        kind = await writes.groups.get_dialog_kind(payload.dialog_id)
        event_ids = await self._receipt_events(writes, kind, payload.dialog_id, origin)
        if event_ids is None:
            try:
                result = await writes.advance_receipt(
                    AdvanceReceiptFacadeCommand(
                        dialog_id=payload.dialog_id,
                        actor_id=payload.user_id,
                        kind=ReceiptKind(payload.kind),
                        through_message_id=payload.through_message_id,
                    )
                )
            except PERMANENT_RECEIPT_ERRORS:
                kind = await writes.groups.get_dialog_kind(payload.dialog_id)
                event_ids = await self._receipt_events(
                    writes, kind, payload.dialog_id, origin
                )
                if event_ids is None:
                    rejected = await self._rejections.put_once(
                        command.command_id,
                        CommandRejection(
                            intent_hash=origin.intent_hash, code="receipt.rejected"
                        ),
                    )
                    await self._confirm_rejection(command, rejected, origin.intent_hash)
                else:
                    await self._wait_for_ack(event_ids)
                return
            if not result.changed and result.dialog_kind is DialogKind.DIRECT:
                await writes.messages.direct_receipts.accept_noop(
                    payload.dialog_id, origin
                )
            event_ids = await self._receipt_events(
                writes, result.dialog_kind, payload.dialog_id, origin
            )
            if event_ids is None:
                raise StorageUnavailableError("Receipt acceptance is not available")
        await self._wait_for_ack(event_ids)

    @staticmethod
    async def _receipt_events(
        writes: MessageWrites,
        kind: DialogKind | None,
        dialog_id: UUID,
        origin: KafkaReceiptOrigin,
    ) -> tuple[UUID, ...] | None:
        if kind is DialogKind.DIRECT:
            return await writes.messages.direct_receipts.event_ids(dialog_id, origin)
        if kind is DialogKind.GROUP:
            return await writes.messages.group_receipts.event_ids(dialog_id, origin)
        return None

    @storage_boundary
    async def _confirm_rejection(
        self, command: CommandEnvelope, rejected: CommandRejection, fingerprint: str
    ) -> None:
        if rejected.intent_hash != fingerprint:
            raise CommandIntentConflictError("Broker command intent conflicts")
        if rejected.event is not None:
            if self._send_rejection_sync_enabled and isinstance(command, SendEnvelope):
                await self._journal.append(
                    command.payload.user_id,
                    SendRejectionNotice(
                        event_id=rejected.event.id,
                        dialog_id=command.payload.dialog_id,
                        rejection=SendRejectionDTO(
                            client_message_id=command.payload.client_message_id,
                            code=rejected.code,
                        ),
                    ),
                )
            await self._outbox.save_messages((rejected.event,))
            await self._wait_for_ack((rejected.event.id,))

    async def _wait_for_ack(self, event_ids: tuple[UUID, ...]) -> None:
        pending = set(event_ids)
        async with asyncio.timeout(OUTBOX_ACK_TIMEOUT_SECONDS):
            while pending:
                for batch in batched(tuple(pending), OUTBOX_READ_BATCH, strict=False):
                    outcomes = await asyncio.gather(
                        *(self._publication_confirmed(event_id) for event_id in batch),
                        return_exceptions=True,
                    )
                    for event_id, outcome in zip(batch, outcomes, strict=True):
                        if isinstance(outcome, BaseException):
                            raise outcome
                        if outcome:
                            pending.remove(event_id)
                if pending:
                    await asyncio.sleep(OUTBOX_ACK_POLL_SECONDS)

    async def _publication_confirmed(self, event_id: UUID) -> bool:
        event = await self._outbox.get(event_id)
        if event is None or event.status is OutboxStatus.QUARANTINED:
            raise StorageUnavailableError("Broker result requires recovery")
        if event.status is OutboxStatus.SUCCESS:
            return True
        return self._publish_result is not None and await self._publish_result(event_id)
