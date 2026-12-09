from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from app.application.ports.dto.outbox import OutboxKind, OutboxMessage, OutboxStatus
from app.application.ports.persistence.repositories.outbox import (
    OutboxRepositoryProtocol,
)


@pytest.mark.asyncio
async def test_publishes_stored_event_and_finalizes_after_broker_ack() -> None:
    from app.application.services.outbox_publisher import OutboxPublisher

    now = datetime(2026, 11, 30, tzinfo=UTC)
    event_id = UUID("79b1f0a6-d212-4e98-84c6-a2c19be5dc07")
    target_id = "9c809ae8-561b-45f7-a718-80d3e3866681"
    envelope = {
        "eventId": str(event_id),
        "type": "message.persisted.v1",
        "payload": {"targetUserId": target_id},
    }
    outbox = AsyncMock(spec=OutboxRepositoryProtocol)

    async def claim_batch(
        *,
        owner_token: UUID,
        claimed_at: datetime,
        claim_expires_at: datetime,
        limit: int,
    ) -> list[OutboxMessage]:
        assert limit > 0
        assert claimed_at == now < claim_expires_at
        return [
            OutboxMessage(
                id=event_id,
                kind=OutboxKind.EVENT,
                topic="messaging.events.v1",
                key=target_id,
                type="message.persisted.v1",
                payload=envelope,
                status=OutboxStatus.CLAIMED,
                attempts=1,
                available_at=now,
                claim_token=owner_token,
                claim_expires_at=claim_expires_at,
                created_at=now,
            )
        ]

    async def acknowledge(topic: str, key: str, payload: dict[str, object]) -> None:
        outbox.finalize_published.assert_not_awaited()
        assert (topic, key, payload) == ("messaging.events.v1", target_id, envelope)

    broker = AsyncMock(side_effect=acknowledge)
    outbox.claim_batch.side_effect = claim_batch
    outbox.finalize_published.return_value = True
    publish_times = iter([now, now, now + timedelta(seconds=1)])

    await OutboxPublisher(
        outbox, broker, clock=lambda: next(publish_times)
    ).publish_batch()

    broker.assert_awaited_once()
    outbox.finalize_published.assert_awaited_once_with(
        event_id,
        owner_token=outbox.claim_batch.await_args.kwargs["owner_token"],
        published_at=now + timedelta(seconds=1),
    )


@pytest.mark.asyncio
async def test_lost_broker_ack_leaves_event_eligible_for_retry() -> None:
    from app.application.services.outbox_publisher import OutboxPublisher

    now = datetime(2026, 11, 30, tzinfo=UTC)
    event_id = UUID("79b1f0a6-d212-4e98-84c6-a2c19be5dc07")
    outbox = AsyncMock(spec=OutboxRepositoryProtocol)

    async def claim_batch(
        *,
        owner_token: UUID,
        claimed_at: datetime,
        claim_expires_at: datetime,
        limit: int,
    ) -> list[OutboxMessage]:
        return [
            OutboxMessage(
                id=event_id,
                kind=OutboxKind.EVENT,
                topic="messaging.events.v1",
                key="9c809ae8-561b-45f7-a718-80d3e3866681",
                type="message.persisted.v1",
                payload={"eventId": str(event_id)},
                status=OutboxStatus.CLAIMED,
                attempts=1,
                available_at=claimed_at,
                claim_token=owner_token,
                claim_expires_at=claim_expires_at,
                created_at=claimed_at,
            )
        ]

    outbox.claim_batch.side_effect = claim_batch
    broker = AsyncMock(side_effect=TimeoutError)

    await OutboxPublisher(outbox, broker, clock=lambda: now).publish_batch()

    outbox.finalize_published.assert_not_awaited()
    outbox.schedule_retry.assert_awaited_once()
    retry = outbox.schedule_retry.await_args
    assert retry.args == (event_id,)
    assert (
        retry.kwargs["owner_token"]
        == outbox.claim_batch.await_args.kwargs["owner_token"]
    )
    assert now < retry.kwargs["available_at"] <= now + timedelta(minutes=1)
