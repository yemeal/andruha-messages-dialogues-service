from datetime import datetime
from typing import Annotated, Self
from uuid import UUID, uuid7

from pydantic import Field, model_validator

from app.domain.base import DomainModel, VersionedMutableEntity
from app.domain.clock import ensure_utc
from app.domain.exceptions.messages import (
    InvalidMessageEditMetadataError,
    MessageDeletedError,
    MessageDeletionForbiddenError,
    NotMessageAuthorError,
    PositionDialogMismatchError,
)
from app.domain.value_objects.client_message_id import ClientMessageId
from app.domain.value_objects.message_content import MessageContent
from app.domain.value_objects.message_position import MessagePosition
from app.domain.value_objects.message_send_key import MessageSendKey
from app.domain.value_objects.message_text import MessageText
from app.domain.value_objects.object_id import ObjectId


class MessageDeletion(DomainModel):
    # Keep immutable send identity verifiable after clearing the content.
    attachment_ids: tuple[ObjectId, ...]
    edited_at: datetime | None


class Message(VersionedMutableEntity):
    """
    Сообщение с неизменным ключом отправки, редактируемым текстом и отметкой об
    удалении.
    """

    dialog_id: Annotated[
        UUID, Field(description="Диалог, которому принадлежит сообщение.")
    ]
    sender_id: Annotated[UUID, Field(description="Автор сообщения.")]
    client_message_id: Annotated[
        ClientMessageId,
        Field(description="Клиентский идентификатор логической отправки."),
    ]
    content: Annotated[
        MessageContent | None, Field(description="Текст и ссылки на вложения.")
    ]
    deletion: MessageDeletion | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    position: Annotated[
        MessagePosition, Field(description="Позиция в порядке истории диалога.")
    ]

    @model_validator(mode="after")
    def _validate_position_dialog(self) -> Self:
        if self.position.dialog_id != self.dialog_id:
            raise PositionDialogMismatchError()
        return self

    @model_validator(mode="after")
    def _validate_edit_metadata(self) -> Self:
        if (self.content is None) != self.is_deleted:
            raise InvalidMessageEditMetadataError()
        if self.version == 1 and self.updated_at is not None:
            raise InvalidMessageEditMetadataError()
        if self.version > 1 and self.updated_at is None:
            raise InvalidMessageEditMetadataError()
        if self.deletion is not None and (
            self.updated_at is None
            or (self.deletion.edited_at is None and self.version != 2)
            or (
                self.deletion.edited_at is not None
                and (
                    self.version < 3
                    or not self.created_at <= self.deletion.edited_at <= self.updated_at
                )
            )
        ):
            raise InvalidMessageEditMetadataError()
        return self

    @classmethod
    def create(
        cls,
        *,
        dialog_id: UUID,
        sender_id: UUID,
        client_message_id: ClientMessageId,
        content: MessageContent,
        position: MessagePosition,
        message_id: UUID | None = None,
        now: datetime | None = None,
    ) -> Self:
        """
        Создаёт сообщение-кандидат. За проверку прав автора и сохранение отвечает
        прикладной сценарий.
        """
        return cls(
            id=message_id if message_id is not None else uuid7(),
            dialog_id=dialog_id,
            sender_id=sender_id,
            client_message_id=client_message_id,
            content=content,
            position=position,
            created_at=ensure_utc(now),
            updated_at=None,
            version=1,
        )

    def is_sent_by(self, user_id: UUID) -> bool:
        return self.sender_id == user_id

    def require_author(self, actor_id: UUID) -> None:
        if not self.is_sent_by(actor_id):
            raise NotMessageAuthorError()

    def edit_text(
        self,
        *,
        actor_id: UUID,
        text: str | MessageText | None,
        now: datetime,
    ) -> bool:
        """Меняет текст. При совпадении нормализованного текста возвращает `False`."""
        self.require_author(actor_id)
        if self.content is None:
            raise MessageDeletedError()
        content = MessageContent.from_parts(
            text=text,
            attachments=self.content.attachments,
            attachment_snapshots=self.content.attachment_snapshots,
        )
        return self._apply_changes(now=now, content=content)

    def require_can_delete(self, actor_id: UUID, group_owner_id: UUID | None) -> None:
        if actor_id != group_owner_id and not self.is_sent_by(actor_id):
            raise MessageDeletionForbiddenError()

    def delete(
        self, *, actor_id: UUID, group_owner_id: UUID | None, now: datetime
    ) -> bool:
        self.require_can_delete(actor_id, group_owner_id)
        if self.content is None:
            return False
        candidate = self.model_copy()
        candidate._mark_updated(now)
        deleted = self.__class__.model_validate(
            {
                **candidate.model_dump(),
                "content": None,
                "deletion": MessageDeletion(
                    attachment_ids=self.content.attachments, edited_at=self.edited_at
                ),
            }
        )
        self._replace_state(deleted)
        return True

    @property
    def send_key(self) -> MessageSendKey:
        return MessageSendKey(
            sender_id=self.sender_id, client_message_id=self.client_message_id
        )

    @property
    def text_value(self) -> str | None:
        return self.content.text_value if self.content else None

    @property
    def attachments(self) -> tuple[ObjectId, ...]:
        return self.content.attachments if self.content else ()

    @property
    def is_deleted(self) -> bool:
        return self.deletion is not None

    def matches_send(
        self, dialog_id: UUID, key: MessageSendKey, content: MessageContent
    ) -> bool:
        attachments = (
            self.deletion.attachment_ids if self.deletion else self.attachments
        )
        return (
            self.dialog_id == dialog_id
            and self.send_key == key
            and attachments == content.attachments
            and (
                self.is_deleted
                or self.is_edited
                or self.text_value == content.text_value
            )
        )

    @property
    def is_edited(self) -> bool:
        """Проверяет наличие хотя бы одной правки текста."""
        return self.edited_at is not None

    @property
    def edited_at(self) -> datetime | None:
        """Время последнего реального редактирования текста."""
        return self.deletion.edited_at if self.deletion else self.updated_at
