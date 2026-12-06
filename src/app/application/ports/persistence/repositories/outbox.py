from datetime import datetime
from typing import Protocol
from uuid import UUID

from app.application.ports.dto.outbox import OutboxMessage


class OutboxRepositoryProtocol(Protocol):
    """Хранилище исходящей очереди интеграционных событий сервиса."""

    async def save_messages(self, messages: tuple[OutboxMessage, ...]) -> None:
        """Сохраняет пакет записей исходящей очереди."""
        ...

    async def claim_batch(
        self,
        *,
        owner_token: UUID,
        claimed_at: datetime,
        claim_expires_at: datetime,
        limit: int,
    ) -> list[OutboxMessage]:
        """
        Выдаёт обработчику пакет записей, переводя их в `CLAIMED` на заданный срок.
        """
        ...

    async def claim_message(
        self,
        message_id: UUID,
        *,
        owner_token: UUID,
        claimed_at: datetime,
        claim_expires_at: datetime,
    ) -> OutboxMessage | None:
        """Арендует сохранённую запись по ID, если она готова к публикации."""
        ...

    async def finalize_published(
        self,
        message_id: UUID,
        *,
        owner_token: UUID,
        published_at: datetime,
    ) -> bool:
        """Отмечает успешную публикацию (`SUCCESS`) и сохраняет её время."""
        ...

    async def schedule_retry(
        self,
        message_id: UUID,
        *,
        owner_token: UUID,
        available_at: datetime,
        error_class: str = "TransientPublishError",
    ) -> bool:
        """
        Возвращает запись в очередь (`PENDING`) с заданным временем следующей попытки.
        """
        ...

    async def quarantine(
        self,
        message_id: UUID,
        *,
        owner_token: UUID,
        quarantined_at: datetime,
        error_class: str = "PermanentOutboxPublishError",
    ) -> bool:
        """Отправляет запись в карантин (`QUARANTINED`) и сохраняет время операции."""
        ...
