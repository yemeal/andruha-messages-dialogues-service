import asyncio
import json
import os
from contextlib import suppress
from pathlib import Path
from uuid import uuid7

import pytest
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer, TopicPartition

from app.domain.aggregates.direct_dialog import DirectDialog
from app.domain.clock import utc_now
from app.domain.value_objects.client_message_id import ClientMessageId
from app.domain.value_objects.direct_participants import DirectParticipants
from app.domain.value_objects.message_send_key import MessageSendKey
from app.entrypoints.messaging.consumer import main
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
COMMANDS = "messaging.commands.v1"
EVENTS = "messaging.events.v1"


@pytest.mark.asyncio
@pytest.mark.skipif(BROKER is None, reason="Requires an isolated Kafka broker")
async def test_consumer_publishes_send_results_without_polling_publisher(
    cassandra_session, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    now = utc_now()
    sender, recipient, client_id, command_id, correlation_id = (
        uuid7() for _ in range(5)
    )
    session = AsyncCassandraSession(cassandra_session)
    dialog = DirectDialog.create(
        participants=DirectParticipants.from_user_ids(sender, recipient), now=now
    )
    await CassandraDirectDialogs(session).create_or_get(dialog)
    send_key = MessageSendKey(
        sender_id=sender, client_message_id=ClientMessageId.from_uuid(client_id)
    )
    messages = CassandraMessages(session)
    group = f"andruha-immediate-results-test-{uuid7().hex}"
    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", BROKER)
    monkeypatch.setenv("KAFKA_ALLOW_LOCAL_PLAINTEXT", "1")
    monkeypatch.setenv("KAFKA_COMMAND_GROUP_ID", group)
    monkeypatch.setenv(
        "CQLTRACK_CONTACT_POINTS", os.environ["MESSAGES_TEST_CASSANDRA_HOST"]
    )
    monkeypatch.setenv("CQLTRACK_PORT", os.environ["MESSAGES_TEST_CASSANDRA_PORT"])
    monkeypatch.setenv("CQLTRACK_KEYSPACE", cassandra_session.keyspace)
    monkeypatch.setenv(
        "MESSAGING_CASSANDRA_CONFIG",
        str(Path(__file__).resolve().parents[3] / "cqltrack.yml"),
    )
    monkeypatch.setenv("MESSAGING_COMMAND_RESULT_PUBLISH_ENABLED", "true")
    monkeypatch.setenv("MESSAGING_WORKER_HEALTH_FILE", str(tmp_path / "consumer.ready"))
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
            "text": "Результат сразу после сохранения",
            "attachmentIds": [],
        },
    }

    async with (
        AIOKafkaProducer(bootstrap_servers=BROKER, acks="all") as producer,
        AIOKafkaConsumer(
            bootstrap_servers=BROKER, group_id=group, enable_auto_commit=False
        ) as offsets,
        AIOKafkaConsumer(bootstrap_servers=BROKER, enable_auto_commit=False) as events,
    ):
        command_partitions = [
            TopicPartition(COMMANDS, index)
            for index in await producer.partitions_for(COMMANDS)
        ]
        offsets.assign(command_partitions)
        await offsets.commit(await offsets.end_offsets(command_partitions))
        event_partitions = [
            TopicPartition(EVENTS, index)
            for index in await producer.partitions_for(EVENTS)
        ]
        events.assign(event_partitions)
        for partition, offset in (await events.end_offsets(event_partitions)).items():
            events.seek(partition, offset)

        record = await producer.send_and_wait(
            COMMANDS, value=json.dumps(envelope).encode(), key=str(dialog.id).encode()
        )
        worker = asyncio.create_task(main())
        try:
            async with asyncio.timeout(15):
                while await messages.get_by_send_key(send_key) is None:
                    await asyncio.sleep(0.05)

            results = {}
            try:
                async with asyncio.timeout(4):
                    while len(results) < 2:
                        event = json.loads((await events.getone()).value)
                        if event.get("causationId") == str(command_id):
                            results[event["payload"]["targetUserId"]] = event
            except TimeoutError:
                pytest.fail(
                    "Сообщение сохранено, но без фонового издателя события отсутствуют"
                )

            assert results.keys() == {str(sender), str(recipient)}
            sent = results[str(sender)]
            received = results[str(recipient)]
            assert sent["eventType"] == "message.persisted.v1"
            assert sent["payload"]["clientMessageId"] == str(client_id)
            assert received["eventType"] == "message.created.v1"
            assert sent["payload"]["message"] == received["payload"]["message"]
            for event in results.values():
                assert event["correlationId"] == str(correlation_id)

            partition = TopicPartition(record.topic, record.partition)
            async with asyncio.timeout(5):
                while await offsets.committed(partition) != record.offset + 1:
                    await asyncio.sleep(0.05)
        finally:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker
