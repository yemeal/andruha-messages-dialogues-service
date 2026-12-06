import asyncio
import json
import os
from datetime import timedelta
from uuid import uuid7

import pytest
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer

from app.application.events.factory import EventFactory
from app.application.ports.dto.outbox import OutboxStatus
from app.application.services.outbox_publisher import OutboxPublisher
from app.domain.clock import utc_now
from app.infrastructure.messaging.kafka_publisher import KafkaEventPublisher
from app.infrastructure.persistence.cassandra.recovery.outbox import CassandraOutbox

BROKER = os.environ.get("MESSAGES_TEST_KAFKA_BOOTSTRAP")


@pytest.mark.asyncio
@pytest.mark.skipif(BROKER is None, reason="Requires an isolated Kafka broker")
async def test_lost_publish_ack_retries_the_same_outbox_envelope(cassandra_session):
    now = utc_now()

    def clock():
        return now

    original = EventFactory(clock=clock).create_message_rejected(
        target_user_id=uuid7(),
        dialog_id=uuid7(),
        client_message_id=uuid7(),
        code="dialog.not_found",
        correlation_id=uuid7(),
    )
    repository = CassandraOutbox(cassandra_session, clock=clock)
    await repository.save_messages((original,))

    async with (
        AIOKafkaProducer(bootstrap_servers=BROKER, acks="all") as producer,
        AIOKafkaConsumer(
            original.topic, bootstrap_servers=BROKER, auto_offset_reset="earliest"
        ) as observer,
    ):
        broker = KafkaEventPublisher(producer)

        async def lose_ack(topic, key, payload):
            await broker.publish(topic, key, payload)
            raise TimeoutError("Published but ACK did not reach the outbox worker")

        assert (
            await OutboxPublisher(repository, lose_ack, clock=clock).publish_batch()
            == 1
        )
        pending = await repository.get(original.id)
        assert pending is not None and pending.status is OutboxStatus.PENDING

        now += timedelta(minutes=2)
        reopened = CassandraOutbox(cassandra_session, clock=clock)
        publisher = OutboxPublisher(reopened, broker.publish, clock=clock)
        assert await publisher.publish_batch() == 1
        assert await publisher.publish_batch() == 0
        published = await reopened.get(original.id)
        assert published is not None and published.status is OutboxStatus.SUCCESS

        records = []
        async with asyncio.timeout(15):
            while len(records) < 2:
                record = await observer.getone()
                if json.loads(record.value)["eventId"] == str(original.id):
                    records.append(record)
        first, retry = records
        assert first.key == retry.key == original.key.encode()
        assert first.value == retry.value
        assert json.loads(retry.value) == original.payload
