import asyncio
import json
import os
from unittest.mock import AsyncMock
from uuid import UUID, uuid7

import pytest
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer, TopicPartition

from app.application.commands.dialogues.send_direct_message.command import (
    SendDirectMessageCommand,
)
from app.application.commands.dialogues.send_direct_message.handler import (
    SendDirectMessageHandler,
)
from app.application.ports.dto.outbox import OutboxStatus
from app.application.ports.objects.attachments import AttachmentVerifierProtocol
from app.application.services.outbox_publisher import OutboxPublisher
from app.domain.aggregates.direct_dialog import DirectDialog
from app.domain.clock import utc_now
from app.domain.value_objects.client_message_id import ClientMessageId
from app.domain.value_objects.direct_participants import DirectParticipants
from app.domain.value_objects.message_send_key import MessageSendKey
from app.entrypoints.messaging.consumer import consume_commands
from app.infrastructure.bootstrap.messaging import MessageWrites
from app.infrastructure.messaging.kafka_commands import COMMAND_PRODUCER, COMMAND_TOPIC
from app.infrastructure.messaging.kafka_publisher import KafkaEventPublisher
from app.infrastructure.persistence.cassandra.driver.async_session import (
    AsyncCassandraSession,
)
from app.infrastructure.persistence.cassandra.repositories.command_rejections import (
    CassandraCommandRejections,
)

BROKER = os.environ.get("MESSAGES_TEST_KAFKA_BOOTSTRAP")


@pytest.mark.asyncio
@pytest.mark.skipif(BROKER is None, reason="Requires an isolated Kafka broker")
async def test_legacy_attachment_send_keeps_the_partition_moving(
    cassandra_session,
) -> None:
    sender, recipient, object_id, prior_id, rejected_id, text_id = (
        uuid7() for _ in range(6)
    )
    session = AsyncCassandraSession(cassandra_session)
    writes = MessageWrites(session)
    dialog = DirectDialog.create(
        participants=DirectParticipants.from_user_ids(sender, recipient)
    )
    await writes.direct.create_or_get(dialog)

    def send_key(client_id: UUID) -> MessageSendKey:
        return MessageSendKey(
            sender_id=sender, client_message_id=ClientMessageId.from_uuid(client_id)
        )

    legacy_send = SendDirectMessageHandler(
        writes.direct,
        writes.messages,
        AsyncMock(spec=AttachmentVerifierProtocol),
        utc_now,
        uuid7,
    )
    await legacy_send(
        SendDirectMessageCommand(
            dialog_id=dialog.id,
            actor_id=sender,
            client_message_id=prior_id,
            text="Legacy media",
            attachment_ids=(object_id,),
        )
    )
    original_events = await writes.messages.send_event_ids(
        dialog.id, send_key(prior_id)
    )

    def envelope(
        command_id: UUID, client_id: UUID, text: str, *attachments: UUID
    ) -> bytes:
        return json.dumps(
            {
                "commandId": str(command_id),
                "commandType": "message.send.v1",
                "schemaVersion": 1,
                "issuedAt": utc_now().isoformat(),
                "producer": COMMAND_PRODUCER,
                "correlationId": str(uuid7()),
                "payload": {
                    "userId": str(sender),
                    "dialogId": str(dialog.id),
                    "clientMessageId": str(client_id),
                    "text": text,
                    "attachmentIds": [str(attachment) for attachment in attachments],
                },
            }
        ).encode()

    prior_command, rejected_command, text_command = uuid7(), uuid7(), uuid7()
    rejected = envelope(rejected_command, rejected_id, "Unsupported media", object_id)
    group = "andruha-m4-legacy-attachments-" + uuid7().hex
    options = {"bootstrap_servers": BROKER}
    stopping = asyncio.Event()
    async with (
        AIOKafkaProducer(**options, acks="all") as producer,
        AIOKafkaConsumer(
            **options, group_id=group, enable_auto_commit=False
        ) as observer,
    ):
        partitions = [
            TopicPartition(COMMAND_TOPIC, number)
            for number in await producer.partitions_for(COMMAND_TOPIC)
        ]
        observer.assign(partitions)
        await observer.commit(await observer.end_offsets(partitions))
        partition = TopicPartition(COMMAND_TOPIC, 0)
        for value in (
            envelope(prior_command, prior_id, "Legacy media", object_id),
            rejected,
            envelope(text_command, text_id, "Text after unsupported media"),
            rejected,
        ):
            metadata = await producer.send_and_wait(
                COMMAND_TOPIC,
                value=value,
                key=str(dialog.id).encode(),
                partition=partition.partition,
            )

        relay = OutboxPublisher(
            writes.messages.outbox, KafkaEventPublisher(producer).publish
        )
        async with asyncio.TaskGroup() as workers:
            workers.create_task(
                consume_commands(session, options, group_id=group, stopping=stopping)
            )
            try:
                async with asyncio.timeout(20):
                    while await observer.committed(partition) != metadata.offset + 1:
                        await relay.publish_batch()
                        await asyncio.sleep(0.05)
            finally:
                stopping.set()

    assert await writes.messages.send_event_ids(dialog.id, send_key(prior_id)) == (
        original_events
    )
    assert await writes.messages.get_by_send_key(send_key(rejected_id)) is None
    text = await writes.messages.get_by_send_key(send_key(text_id))
    assert text is not None and text.position.value == 2
    assert text.text_value == "Text after unsupported media"
    rejections = CassandraCommandRejections(session)
    assert await rejections.get(prior_command) is None
    outcome = await rejections.get(rejected_command)
    assert outcome is not None and outcome.event is not None
    assert outcome.code == "message.invalid_content"
    result = await writes.messages.outbox.get(outcome.event.id)
    assert result is not None and result.status is OutboxStatus.SUCCESS
    assert result.payload["payload"] == {
        "targetUserId": str(sender),
        "clientMessageId": str(rejected_id),
        "dialogId": str(dialog.id),
        "code": "message.invalid_content",
        "retryable": False,
    }
