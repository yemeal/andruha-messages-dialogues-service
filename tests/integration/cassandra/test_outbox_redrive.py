import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import uuid7

import pytest

from app.application.events.factory import EventFactory
from app.application.ports.dto.outbox import OutboxStatus
from app.application.services.outbox_publisher import OutboxPublisher
from app.domain.clock import utc_now
from app.infrastructure.persistence.cassandra.recovery.outbox import CassandraOutbox


@pytest.mark.asyncio
async def test_quarantined_event_redrives_after_restart_with_original_identity(
    cassandra_session,
) -> None:
    outbox = CassandraOutbox(cassandra_session)
    original = EventFactory().create_message_rejected(
        target_user_id=uuid7(),
        client_message_id=uuid7(),
        dialog_id=uuid7(),
        code="dialog.not_found",
        correlation_id=uuid7(),
    )
    await outbox.save_messages((original,))
    first_owner = uuid7()
    now = utc_now()
    assert await outbox.claim_batch(
        owner_token=first_owner,
        claimed_at=now,
        claim_expires_at=now + timedelta(seconds=30),
        limit=1,
    )
    assert await outbox.quarantine(
        original.id, owner_token=first_owner, quarantined_at=utc_now()
    )
    assert await asyncio.gather(
        outbox.request_redrive(original.id), outbox.request_redrive(original.id)
    ) == [True, True]

    cold = CassandraOutbox(cassandra_session)

    async def ack_publish(topic, key, payload):
        assert not await cold.finalize_published(
            original.id, owner_token=first_owner, published_at=utc_now()
        )

    publish = AsyncMock(side_effect=ack_publish)
    publisher = OutboxPublisher(cold, publish)
    assert await publisher.publish_batch() == 1
    publish.assert_awaited_once_with(original.topic, original.key, original.payload)
    current = await cold.get(original.id)
    assert current is not None
    assert current.status is OutboxStatus.SUCCESS
    assert current.redrive_count == 1
    assert current.attempts == 1
    assert not await cold.request_redrive(original.id)
    assert await publisher.publish_batch() == 0
