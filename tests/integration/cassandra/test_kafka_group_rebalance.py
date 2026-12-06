import asyncio
import json
import os
from contextlib import AsyncExitStack
from uuid import uuid7

import pytest
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer, TopicPartition
from aiokafka.admin import AIOKafkaAdminClient
from aiokafka.coordinator.protocol import ConsumerProtocolMemberAssignment

from app.application.ports.dto.outbox import OutboxStatus
from app.application.services.outbox_publisher import OutboxPublisher
from app.domain.aggregates.direct_dialog import DirectDialog
from app.domain.clock import utc_now
from app.domain.value_objects.client_message_id import ClientMessageId
from app.domain.value_objects.direct_participants import DirectParticipants
from app.domain.value_objects.message_send_key import MessageSendKey
from app.entrypoints.messaging.consumer import consume_commands
from app.infrastructure.messaging.kafka_commands import COMMAND_PRODUCER, COMMAND_TOPIC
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


async def _partition_owner(
    admin: AIOKafkaAdminClient,
    group: str,
    partition: TopicPartition,
    *,
    previous: str | None = None,
) -> str:
    async with asyncio.timeout(15):
        while True:
            [report] = await admin.describe_consumer_groups([group])
            [(error, _, state, _, _, members, *_)] = report.groups
            if not error and state == "Stable" and len(members) == 1:
                [(member, _, _, _, assignment)] = members
                assigned = ConsumerProtocolMemberAssignment.decode(assignment)
                if member != previous and partition in assigned.partitions():
                    return member
            await asyncio.sleep(0.1)


@pytest.mark.asyncio
@pytest.mark.skipif(BROKER is None, reason="Requires an isolated Kafka broker")
async def test_rebalance_recovers_durable_send_before_offset_commit(
    cassandra_session,
) -> None:
    session = AsyncCassandraSession(cassandra_session)
    messages = CassandraMessages(session)
    sender, recipient, client_id, command_id, correlation_id = (
        uuid7() for _ in range(5)
    )
    dialog = DirectDialog.create(
        participants=DirectParticipants.from_user_ids(sender, recipient)
    )
    await CassandraDirectDialogs(session).create_or_get(dialog)
    key = MessageSendKey(
        sender_id=sender, client_message_id=ClientMessageId.from_uuid(client_id)
    )
    envelope = {
        "commandId": str(command_id),
        "commandType": "message.send.v1",
        "schemaVersion": 1,
        "issuedAt": utc_now().isoformat(),
        "producer": COMMAND_PRODUCER,
        "correlationId": str(correlation_id),
        "payload": {
            "userId": str(sender),
            "dialogId": str(dialog.id),
            "clientMessageId": str(client_id),
            "text": "Через смену consumer",
            "attachmentIds": [],
        },
    }
    group = "andruha-m4-rebalance-test-" + uuid7().hex
    options = {"bootstrap_servers": BROKER}
    first_stop = asyncio.Event()
    second_stop = asyncio.Event()

    async with AsyncExitStack() as clients:
        producer = await clients.enter_async_context(
            AIOKafkaProducer(**options, acks="all")
        )
        observer = await clients.enter_async_context(
            AIOKafkaConsumer(**options, group_id=group, enable_auto_commit=False)
        )
        admin = AIOKafkaAdminClient(**options)
        clients.push_async_callback(admin.close)
        await admin.start()

        partitions = [
            TopicPartition(COMMAND_TOPIC, number)
            for number in await producer.partitions_for(COMMAND_TOPIC)
        ]
        observer.assign(partitions)
        await observer.commit(await observer.end_offsets(partitions))
        metadata = await producer.send_and_wait(
            COMMAND_TOPIC,
            value=json.dumps(envelope).encode(),
            key=str(dialog.id).encode(),
        )
        partition = TopicPartition(metadata.topic, metadata.partition)

        async with asyncio.TaskGroup() as workers:
            first = workers.create_task(
                consume_commands(session, options, group_id=group, stopping=first_stop)
            )
            try:
                first_owner = await _partition_owner(admin, group, partition)
                async with asyncio.timeout(12):
                    while (accepted := await messages.get_by_send_key(key)) is None:
                        await asyncio.sleep(0.1)
                assert await observer.committed(partition) == metadata.offset
                event_ids = await messages.send_event_ids(dialog.id, key)
                assert len(event_ids) == 2
                originals = {}
                for event_id in event_ids:
                    event = await messages.outbox.get(event_id)
                    assert event is not None and event.status is OutboxStatus.PENDING
                    originals[event_id] = event.payload

                workers.create_task(
                    consume_commands(
                        session, options, group_id=group, stopping=second_stop
                    )
                )
                first_stop.set()
                await asyncio.wait_for(first, timeout=16)
                second_owner = await _partition_owner(
                    admin, group, partition, previous=first_owner
                )
                assert second_owner != first_owner
                assert await observer.committed(partition) == metadata.offset

                relay = OutboxPublisher(
                    messages.outbox, KafkaEventPublisher(producer).publish
                )
                assert await relay.publish_batch() == len(originals)
                async with asyncio.timeout(10):
                    while await observer.committed(partition) == metadata.offset:
                        await asyncio.sleep(0.1)
                assert await observer.committed(partition) == metadata.offset + 1
                assert await messages.get_by_send_key(key) == accepted
                assert await messages.send_event_ids(dialog.id, key) == event_ids
                for event_id, envelope in originals.items():
                    event = await messages.outbox.get(event_id)
                    assert event is not None and event.status is OutboxStatus.SUCCESS
                    assert event.payload == envelope
            finally:
                first_stop.set()
                second_stop.set()
