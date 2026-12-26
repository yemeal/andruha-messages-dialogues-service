from datetime import datetime
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from app.application.dto.base import BaseDTO
from app.domain.aggregates.message import Message
from app.domain.value_objects.group_profile import FileBanner, MediaCrop
from app.domain.value_objects.message_content import AttachmentSnapshot, MessageContent
from app.domain.value_objects.message_send_key import MessageSendKey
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
    BANNER = "profile_banner"
    BANNER_SOURCE = "profile_banner_source"


class BannerVerifierProtocol(Protocol):
    async def verify_banner(
        self, owner_id: UUID, source_id: UUID, banner: FileBanner
    ) -> MediaCrop: ...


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
        self,
        sender_id: UUID,
        attachments: tuple[ObjectId, ...],
        *,
        client_message_id: UUID | None = None,
    ) -> tuple[AttachmentSnapshot, ...] | None:
        """
        Проверяет в Object Storage готовность всех вложений и право отправителя их
        прикрепить.
        """
        ...


class AttachmentRelease(BaseDTO):
    owner_id: UUID
    client_message_id: UUID
    object_ids: tuple[UUID, ...]

    @classmethod
    def from_deleted(cls, message: Message) -> AttachmentRelease | None:
        if not message.deletion or not message.deletion.attachment_ids:
            return None
        return cls(
            owner_id=message.sender_id,
            client_message_id=message.client_message_id.value,
            object_ids=tuple(item.value for item in message.deletion.attachment_ids),
        )


class AttachmentReleaseProtocol(Protocol):
    async def release(self, request: AttachmentRelease) -> None: ...


async def verified_message_content(
    verifier: AttachmentVerifierProtocol,
    send_key: MessageSendKey,
    content: MessageContent,
) -> MessageContent:
    if not content.attachments:
        return content
    snapshots = await verifier.require_ready(
        send_key.sender_id,
        content.attachments,
        client_message_id=send_key.client_message_id.value,
    )
    if snapshots is None:
        return content
    return MessageContent.from_parts(
        text=content.text,
        attachments=content.attachments,
        attachment_snapshots=snapshots,
    )
