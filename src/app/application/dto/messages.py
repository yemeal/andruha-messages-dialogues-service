from datetime import datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import Field

from app.application.dto.attachments import AttachmentSnapshotDTO
from app.application.dto.base import BaseDTO
from app.domain.aggregates.message import Message


class MessageDTO(BaseDTO):
    id: UUID
    dialog_id: UUID
    sender_id: UUID
    client_message_id: UUID
    text: str | None
    attachment_ids: tuple[UUID, ...]
    position: int
    version: int
    created_at: datetime
    edited_at: datetime | None
    is_edited: bool = False
    attachments: tuple[AttachmentSnapshotDTO, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )

    @classmethod
    def from_domain(cls, message: Message) -> Self:
        return cls(
            id=message.id,
            dialog_id=message.dialog_id,
            sender_id=message.sender_id,
            client_message_id=message.client_message_id.value,
            text=message.text_value,
            attachment_ids=tuple(item.value for item in message.attachments),
            position=message.position.value,
            version=message.version,
            created_at=message.created_at,
            edited_at=message.edited_at,
            is_edited=message.is_edited,
            attachments=attachment_snapshots(message),
        )


def attachment_snapshots(message: Message) -> tuple[AttachmentSnapshotDTO, ...]:
    if message.content is None:
        return ()
    return tuple(
        AttachmentSnapshotDTO.model_validate(snapshot, from_attributes=True)
        for snapshot in message.content.attachment_snapshots
    )


class MessageTombstoneDTO(BaseDTO):
    id: UUID
    dialog_id: UUID
    position: int
    version: int
    is_deleted: Literal[True] = True
    legacy_message: MessageDTO | None = Field(default=None, exclude=True)

    @classmethod
    def from_domain(cls, message: Message) -> Self:
        return cls(
            id=message.id,
            dialog_id=message.dialog_id,
            position=message.position.value,
            version=message.version,
            legacy_message=MessageDTO.from_domain(message)
            if message.is_deleted
            else None,
        )


type MessageSnapshotDTO = MessageDTO | MessageTombstoneDTO


def message_snapshot(message: Message) -> MessageSnapshotDTO:
    if message.is_deleted:
        return MessageTombstoneDTO.from_domain(message)
    return MessageDTO.from_domain(message)


class EditGroupMessageTextResult(BaseDTO):
    message: MessageSnapshotDTO
    group_version: int | None
    changed: bool
