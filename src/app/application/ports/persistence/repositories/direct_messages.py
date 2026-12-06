from typing import Protocol
from uuid import UUID

from app.domain.aggregates.message import Message
from app.domain.value_objects.message_send_key import MessageSendKey


class DirectMessageRepositoryProtocol(Protocol):
    """
    Хранилище сообщений личных и сохранённых диалогов.

    Гарантирует уникальность ключа отправки и строго возрастающие позиции в диалоге.
    """

    async def get_by_send_key(self, send_key: MessageSendKey) -> Message | None:
        """Читает отправку по ключу после завершения записи и построения проекций."""
        ...

    async def get_last_position(self, dialog_id: UUID) -> int:
        """Возвращает последнюю позицию сообщения или 0 для пустого диалога."""
        ...

    async def get_message_by_id(
        self, dialog_id: UUID, message_id: UUID
    ) -> Message | None:
        """Ищет сообщение по ID в пределах диалога."""
        ...

    async def save_message(
        self, message: Message, *, idempotency_key: MessageSendKey
    ) -> Message:
        """Атомарно сохраняет сообщение и резервирует ключ отправки."""
        ...
