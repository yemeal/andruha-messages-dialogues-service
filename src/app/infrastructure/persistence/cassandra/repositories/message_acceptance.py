"""Читает состояние принятых сообщений из ограниченного журнала команд."""

from uuid import UUID

from pydantic import BaseModel, Field

from app.application.dto.messages import EditGroupMessageTextResult, MessageTombstoneDTO
from app.application.events.factory import message_event_for_recipient
from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.ports.dto.outbox import OutboxMessage
from app.domain.aggregates.message import Message
from app.infrastructure.persistence.cassandra.driver.async_session import (
    AsyncCassandraSession,
)
from app.infrastructure.persistence.cassandra.driver.statements import serial_read
from app.infrastructure.persistence.cassandra.limits import WORK_CAPACITY

EDIT_KIND = "message_edit"
DELETE_KIND = "message_delete"
CHANGE_KINDS = (EDIT_KIND, DELETE_KIND)


class SendAcceptance(BaseModel):
    message: Message
    events: tuple[OutboxMessage, ...]

    # Freeze the wire envelope once, together with the accepted recipient set.
    group_recipients: tuple[UUID, ...] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    created_template: OutboxMessage | None = Field(
        default=None, exclude_if=lambda v: v is None
    )

    def recipient_event(self, user_id: UUID) -> OutboxMessage:
        template = self.created_template
        if template is None:
            raise StorageUnavailableError("Group recipient envelope is missing")
        return message_event_for_recipient(template, user_id)


class MessageChange(BaseModel):
    result: EditGroupMessageTextResult | MessageTombstoneDTO
    candidate: Message | None
    recipients: tuple[UUID, ...]
    event: OutboxMessage | None


class _AcceptedRow(BaseModel):
    command_kind: str
    result: str


async def pending_messages(
    session: AsyncCassandraSession, dialog_id: UUID
) -> dict[UUID, Message]:
    page = await session.execute(
        serial_read(
            "SELECT command_kind, result FROM canonical_rows WHERE dialog_id=%s "
            "AND row_key >= 'command:' AND row_key < 'send;' LIMIT %s",
            partition=dialog_id,
        ),
        (dialog_id, WORK_CAPACITY),
    )
    pending: dict[UUID, Message] = {}
    for row in page.current_rows:
        record = _AcceptedRow.model_validate(row, from_attributes=True)
        if record.command_kind == "send":
            message = SendAcceptance.model_validate_json(record.result).message
        elif record.command_kind in CHANGE_KINDS:
            message = MessageChange.model_validate_json(record.result).candidate
        else:
            continue
        if message is not None:
            previous = pending.get(message.id)
            if previous is None or previous.version < message.version:
                pending[message.id] = message
    return pending
