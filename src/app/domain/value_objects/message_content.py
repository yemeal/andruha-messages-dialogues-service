import base64
import binascii
from collections.abc import Iterable
from typing import Annotated, Any, Self
from uuid import UUID

from pydantic import Field, field_serializer, field_validator, model_validator

from app.domain.base import DomainModel
from app.domain.exceptions.messages import (
    EmptyMessageContentError,
    InvalidMessageAttachmentsError,
)
from app.domain.limits import MAX_MESSAGE_ATTACHMENTS
from app.domain.value_objects.message_text import MessageText
from app.domain.value_objects.object_id import ObjectId

MAX_ATTACHMENT_BYTES = 25 * 1024**2
MAX_TOTAL_ATTACHMENT_BYTES = 50 * 1024**2
MAX_ATTACHMENT_NAME_LENGTH = 255
MAX_MICRO_PREVIEW_BYTES = 512
MAX_MICRO_PREVIEW_BASE64_LENGTH = 4 * ((MAX_MICRO_PREVIEW_BYTES + 2) // 3)


class AttachmentSnapshot(DomainModel):
    """Неизменяемые метаданные проверенного объекта."""

    object_id: UUID
    media_type: str = Field(min_length=1, max_length=255)
    size_bytes: int = Field(ge=1, le=MAX_ATTACHMENT_BYTES)
    sha256_base64: str = Field(pattern=r"^[A-Za-z0-9+/]{43}=$")
    file_name: str | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_ATTACHMENT_NAME_LENGTH,
        pattern=r"^[^/\\\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]+$",
        exclude_if=lambda value: value is None,
    )
    as_file: bool = Field(
        default=False, strict=True, exclude_if=lambda value: not value
    )
    micro_preview: str | None = Field(
        default=None,
        max_length=MAX_MICRO_PREVIEW_BASE64_LENGTH,
        exclude_if=lambda value: value is None,
    )

    @model_validator(mode="after")
    def _validate_micro_preview(self) -> Self:
        if self.micro_preview is None:
            return self
        if self.as_file or self.media_type not in {
            "image/jpeg",
            "image/png",
            "image/gif",
            "image/webp",
            "video/mp4",
        }:
            raise ValueError("micro preview is only available for visual media")
        try:
            data = base64.b64decode(self.micro_preview, validate=True)
        except (binascii.Error, ValueError) as error:
            raise ValueError("invalid micro preview") from error
        if (
            not 12 < len(data) <= MAX_MICRO_PREVIEW_BYTES
            or data[:4] != b"RIFF"
            or data[8:12] != b"WEBP"
            or base64.b64encode(data).decode("ascii") != self.micro_preview
        ):
            raise ValueError("invalid micro preview")
        return self


class MessageContent(DomainModel):
    """
    Проверенный текст и ID вложений. Для сообщения нужна хотя бы одна из этих частей.
    """

    text: Annotated[
        MessageText | None,
        Field(
            default=None,
            description="Текстовое содержимое сообщения, если оно есть.",
        ),
    ]
    attachments: Annotated[
        tuple[ObjectId, ...],
        Field(default=(), description="Идентификаторы объектов в порядке отправки."),
    ]
    attachment_snapshots: tuple[AttachmentSnapshot, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )

    @field_validator("text", mode="before")
    @classmethod
    def _validate_text(cls, value: Any) -> MessageText | None:
        if isinstance(value, MessageText):
            return value
        if isinstance(value, str):
            if not value.strip():
                return None
            return MessageText.from_str(value)
        return value

    @model_validator(mode="after")
    def _validate_nonempty(self) -> Self:
        if self.text is None and not self.attachments:
            raise EmptyMessageContentError()
        if len(self.attachments) > MAX_MESSAGE_ATTACHMENTS:
            raise InvalidMessageAttachmentsError()
        if len(self.attachments) != len(set(self.attachments)):
            raise InvalidMessageAttachmentsError()
        if self.attachment_snapshots and (
            tuple(item.object_id for item in self.attachment_snapshots)
            != tuple(item.value for item in self.attachments)
            or sum(item.size_bytes for item in self.attachment_snapshots)
            > MAX_TOTAL_ATTACHMENT_BYTES
        ):
            raise InvalidMessageAttachmentsError()
        return self

    @field_serializer("attachments")
    def _serialize_attachments(self, values: tuple[ObjectId, ...]) -> tuple[UUID, ...]:
        return tuple(reference.value for reference in values)

    @classmethod
    def from_text(cls, raw_text: str | MessageText) -> Self:
        """Создаёт содержимое сообщения из строки или `MessageText`."""
        if isinstance(raw_text, MessageText):
            return cls(text=raw_text)
        return cls(text=MessageText.from_str(raw_text))

    @classmethod
    def from_parts(
        cls,
        *,
        text: str | MessageText | None = None,
        attachments: Iterable[ObjectId | UUID] = (),
        attachment_snapshots: tuple[AttachmentSnapshot, ...] = (),
    ) -> Self:
        """Создаёт содержимое из текста, вложений или обеих частей."""
        return cls.model_validate(
            {
                "text": text,
                "attachments": tuple(attachments),
                "attachment_snapshots": attachment_snapshots,
            }
        )

    @property
    def text_value(self) -> str | None:
        """
        Возвращает нормализованную строку текста сообщения.
        """
        return self.text.value if self.text is not None else None
