import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid7

import structlog

from app.application.ports.dto.outbox import OutboxMessage
from app.application.ports.persistence.repositories.outbox import (
    OutboxRepositoryProtocol,
)
from app.domain.clock import utc_now

BATCH_SIZE = 8
CLAIM_TTL = timedelta(seconds=60)
PUBLISH_TIMEOUT_SECONDS = 5
MAX_ATTEMPTS = 8
MAX_BACKOFF_SECONDS = 60
logger = structlog.get_logger()


class PublishUnavailableError(Exception):
    """Брокер не подтвердил публикацию, результат может быть неизвестен."""


class InvalidPublishRecordError(Exception):
    """Сохранённую запись невозможно опубликовать повторной попыткой."""


class OutboxPublisher:
    """Публикует сохранённые конверты и завершает только действующие claim."""

    def __init__(
        self,
        outbox: OutboxRepositoryProtocol,
        publish: Callable[[str, str, dict[str, Any]], Awaitable[None]],
        *,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._outbox = outbox
        self._publish = publish
        self._clock = clock

    async def publish_batch(self, *, stopping: asyncio.Event | None = None) -> int:
        if stopping is not None and stopping.is_set():
            return 0
        token = uuid7()
        now = self._clock()
        messages = await self._outbox.claim_batch(
            owner_token=token,
            claimed_at=now,
            claim_expires_at=now + CLAIM_TTL,
            limit=BATCH_SIZE,
        )
        for message in messages:
            if stopping is not None and stopping.is_set():
                break
            await self._publish_claimed(message, token)
        return len(messages)

    async def publish_message(self, message_id: UUID) -> bool:
        """Публикует готовую запись по ID и подтверждает её состояние после ACK."""
        token = uuid7()
        now = self._clock()
        message = await self._outbox.claim_message(
            message_id,
            owner_token=token,
            claimed_at=now,
            claim_expires_at=now + CLAIM_TTL,
        )
        return message is not None and await self._publish_claimed(message, token)

    async def _publish_claimed(self, message: OutboxMessage, token: UUID) -> bool:
        expires_at = message.claim_expires_at
        if expires_at is None or expires_at <= self._clock():
            return False
        try:
            async with asyncio.timeout(PUBLISH_TIMEOUT_SECONDS):
                await self._publish(message.topic, message.key, message.payload)
        except (
            PublishUnavailableError,
            InvalidPublishRecordError,
            TimeoutError,
        ) as error:
            await self._record_failure(message, token, error)
            return False
        return await self._outbox.finalize_published(
            message.id, owner_token=token, published_at=self._clock()
        )

    async def _record_failure(
        self, message: OutboxMessage, token: UUID, error: Exception
    ) -> None:
        now = self._clock()
        error_class = type(error).__name__
        if (
            isinstance(error, InvalidPublishRecordError)
            or message.attempts >= MAX_ATTEMPTS
        ):
            quarantined = await self._outbox.quarantine(
                message.id,
                owner_token=token,
                quarantined_at=now,
                error_class=error_class,
            )
            if quarantined:
                logger.warning(
                    "outbox_event_quarantined",
                    event_id=str(message.id),
                    attempts=message.attempts,
                    error_class=error_class,
                )
            return
        delay = min(2 ** max(0, message.attempts - 1), MAX_BACKOFF_SECONDS)
        await self._outbox.schedule_retry(
            message.id,
            owner_token=token,
            available_at=now + timedelta(seconds=delay),
            error_class=error_class,
        )
