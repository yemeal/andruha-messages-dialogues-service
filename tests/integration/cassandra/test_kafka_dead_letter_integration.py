import asyncio
import json
import os
from base64 import b64encode
from uuid import uuid7

import pytest
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer, TopicPartition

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


@pytest.mark.asyncio
@pytest.mark.skipif(BROKER is None, reason="Requires an isolated Kafka broker")
async def test_invalid_kafka_command_reaches_dlq_and_next_command_completes(
    cassandra_session,
):
    options = {"bootstrap_servers": BROKER}
    group = "andruha-m4-command-dlq-test-" + uuid7().hex
    sender, recipient, client_id = uuid7(), uuid7(), uuid7()
    dialog = DirectDialog.create(
        participants=DirectParticipants.from_user_ids(sender, recipient)
    )
    session = AsyncCassandraSession(cassandra_session)
    await CassandraDirectDialogs(session).create_or_get(dialog)
    messages = CassandraMessages(session)
    send_key = MessageSendKey(
        sender_id=sender, client_message_id=ClientMessageId.from_uuid(client_id)
    )
    source_key = str(dialog.id).encode()
    bad_value = b'{"fixture": "missing envelope fields"}'
    valid_value = json.dumps(
        {
            "commandId": str(uuid7()),
            "commandType": "message.send.v1",
            "schemaVersion": 1,
            "issuedAt": utc_now().isoformat(),
            "producer": COMMAND_PRODUCER,
            "correlationId": str(uuid7()),
            "payload": {
                "userId": str(sender),
                "dialogId": str(dialog.id),
                "clientMessageId": str(client_id),
                "text": "Сообщение после отклонённой записи",
                "attachmentIds": [],
            },
        }
    ).encode()
    stopping = asyncio.Event()
    async with (
        AIOKafkaProducer(**options, acks="all") as producer,
        AIOKafkaConsumer(
            **options, group_id=group, enable_auto_commit=False
        ) as observer,
        AIOKafkaConsumer(
            f"{COMMAND_TOPIC}.dlq", **options, auto_offset_reset="earliest"
        ) as dlq,
    ):
        partitions = [
            TopicPartition(COMMAND_TOPIC, number)
            for number in await producer.partitions_for(COMMAND_TOPIC)
        ]
        observer.assign(partitions)
        baseline = await observer.end_offsets(partitions)
        await observer.commit(baseline)
        invalid = await producer.send_and_wait(
            COMMAND_TOPIC, value=bad_value, key=source_key
        )
        valid = await producer.send_and_wait(
            COMMAND_TOPIC, value=valid_value, key=source_key
        )
        assert (
            invalid.partition == valid.partition and valid.offset == invalid.offset + 1
        )
        partition = TopicPartition(COMMAND_TOPIC, valid.partition)
        assert invalid.offset == baseline[partition]
        worker = asyncio.create_task(
            consume_commands(
                session,
                options,
                group_id=group,
                stopping=stopping,
            )
        )
        try:
            async with asyncio.timeout(15):
                while True:
                    rejected = await dlq.getone()
                    envelope = json.loads(rejected.value)
                    if (
                        envelope["source"]["keyBase64"]
                        == b64encode(source_key).decode()
                    ):
                        break
                while await messages.get_by_send_key(send_key) is None:
                    await asyncio.sleep(0.1)
            assert rejected.key == source_key
            assert envelope["source"] == {
                "topic": COMMAND_TOPIC,
                "partition": invalid.partition,
                "offset": invalid.offset,
                "keyBase64": b64encode(source_key).decode(),
            }
            assert envelope["originalValueBase64"] == b64encode(bad_value).decode()
            assert set(envelope["failure"]) == {"code", "stage", "retryable"}
            assert envelope["failure"]["retryable"] is False
            assert await observer.committed(partition) == valid.offset

            relay = OutboxPublisher(
                messages.outbox, KafkaEventPublisher(producer).publish
            )
            assert await relay.publish_batch() == 2
            async with asyncio.timeout(10):
                while await observer.committed(partition) != valid.offset + 1:
                    await asyncio.sleep(0.1)
        finally:
            stopping.set()
            await asyncio.wait_for(worker, timeout=12)
