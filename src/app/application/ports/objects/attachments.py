from typing import Protocol
from uuid import UUID

from app.domain.value_objects.object_id import ObjectId


class AttachmentVerifierProtocol(Protocol):
    async def require_ready(
        self, sender_id: UUID, attachments: tuple[ObjectId, ...]
    ) -> None:
        """
        Проверяет в Object Storage готовность всех вложений и право отправителя их
        прикрепить.
        """
        ...
