import asyncio
import json
import os
from uuid import uuid7

import pytest
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer, TopicPartition

from app.application.services.outbox_publisher import OutboxPublisher
from app.domain.aggregates.direct_dialog import DirectDialog
from app.domain.clock import utc_now
from app.domain.value_objects.client_message_id import ClientMessageId
from app.domain.value_objects.direct_participants import DirectParticipants
from app.domain.value_objects.message_send_key import MessageSendKey
from app.infrastructure.messaging.kafka_publisher import KafkaEventPublisher
from app.infrastructure.persistence.cassandra.driver.async_session import (
    AsyncCassandraSession,
)
from app.infrastructure.persistence.cassandra.repositories.dialogues import (
    CassandraDirectDialogs,
)
from app.infrastructure.persistence.cassandra.repositories.messages import (
    CassandraMessages,
)

BROKER = os.environ.get("MESSAGES_TEST_KAFKA_BOOTSTRAP")


@pytest.mark.asyncio
@pytest.mark.skipif(BROKER is None, reason="Requires an isolated Kafka broker")
async def test_command_offset_waits_for_outbox_broker_ack(cassandra_session) -> None:
    from app.entrypoints.messaging.consumer import consume_commands

    now = utc_now()
    sender, recipient, client_id, command_id, correlation_id = (
        uuid7() for _ in range(5)
    )
    session = AsyncCassandraSession(cassandra_session)
    dialog = DirectDialog.create(
        participants=DirectParticipants.from_user_ids(sender, recipient), now=now
    )
    await CassandraDirectDialogs(session).create_or_get(dialog)
    envelope = {
        "commandId": str(command_id),
        "commandType": "message.send.v1",
        "schemaVersion": 1,
        "issuedAt": now.isoformat(),
        "producer": "andruha-websocket-gateway-service",
        "correlationId": str(correlation_id),
        "payload": {
            "userId": str(sender),
            "dialogId": str(dialog.id),
            "clientMessageId": str(client_id),
            "text": "Kafka до подтверждения публикации",
            "attachmentIds": [],
        },
    }
    key = MessageSendKey(
        sender_id=sender, client_message_id=ClientMessageId.from_uuid(client_id)
    )
    messages = CassandraMessages(session)
    group = "andruha-m4-commands-test-" + uuid7().hex
    stopping = asyncio.Event()
    async with (
        AIOKafkaProducer(bootstrap_servers=BROKER, acks="all") as producer,
        AIOKafkaConsumer(
            bootstrap_servers=BROKER, group_id=group, enable_auto_commit=False
        ) as observer,
    ):
        metadata = await producer.send_and_wait(
            "messaging.commands.v1",
            value=json.dumps(envelope).encode(),
            key=str(dialog.id).encode(),
        )
        partition = TopicPartition(metadata.topic, metadata.partition)
        observer.assign([partition])
        await observer.commit({partition: metadata.offset})
        worker = asyncio.create_task(
            consume_commands(
                session,
                {"bootstrap_servers": BROKER},
                group_id=group,
                stopping=stopping,
            )
        )
        try:
            async with asyncio.timeout(15):
                while await messages.get_by_send_key(key) is None:
                    await asyncio.sleep(0.1)
            assert await observer.committed(partition) == metadata.offset
            ids = await messages.send_event_ids(dialog.id, key)
            assert len(ids) == 2
            relay = OutboxPublisher(
                messages.outbox, KafkaEventPublisher(producer).publish
            )
            assert await relay.publish_batch() == 2
            async with asyncio.timeout(10):
                while await observer.committed(partition) == metadata.offset:
                    await asyncio.sleep(0.1)
            assert await observer.committed(partition) == metadata.offset + 1
            for event_id in ids:
                event = await messages.outbox.get(event_id)
                assert event is not None
                assert event.payload["correlationId"] == str(correlation_id)
                assert event.payload["causationId"] == str(command_id)
        finally:
            stopping.set()
            await asyncio.wait_for(worker, timeout=12)
