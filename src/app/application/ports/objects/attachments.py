from datetime import datetime
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from app.application.dto.base import BaseDTO
from app.domain.value_objects.message_content import AttachmentSnapshot, MessageContent
from app.domain.value_objects.object_id import ObjectId


class AttachmentsUnavailableError(Exception):
    """Временный отказ при обращении в Object Storage."""


class ObjectNotUsableError(Exception):
    """Объект не готов, не принадлежит владельцу или имеет другое назначение."""


class VariantPendingError(Exception):
    """Запрошенное представление ещё формируется."""


class VariantUnavailableError(Exception):
    """Объект не поддерживает это представление или обработка завершилась ошибкой."""


class MediaVariant(StrEnum):
    ORIGINAL = "original"
    THUMBNAIL = "thumbnail"
    PREVIEW = "preview"


class MediaPurpose(StrEnum):
    ATTACHMENT = "message_attachment"
    AVATAR = "avatar"


class MediaDownload(BaseDTO):
    url: str
    expires_at: datetime


class MediaDownloadProtocol(Protocol):
    async def create_download(
        self,
        object_id: UUID,
        purpose: MediaPurpose,
        variant: MediaVariant = MediaVariant.ORIGINAL,
    ) -> MediaDownload: ...


class AttachmentVerifierProtocol(Protocol):
    async def require_ready(
        self, sender_id: UUID, attachments: tuple[ObjectId, ...]
    ) -> tuple[AttachmentSnapshot, ...] | None:
        """
        Проверяет в Object Storage готовность всех вложений и право отправителя их
        прикрепить.
        """
        ...


async def verified_message_content(
    verifier: AttachmentVerifierProtocol, sender_id: UUID, content: MessageContent
) -> MessageContent:
    if not content.attachments:
        return content
    snapshots = await verifier.require_ready(sender_id, content.attachments)
    if snapshots is None:
        return content
    return MessageContent.from_parts(
        text=content.text,
        attachments=content.attachments,
        attachment_snapshots=snapshots,
    )
