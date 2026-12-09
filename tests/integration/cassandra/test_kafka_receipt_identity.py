from uuid import uuid7

import pytest

from app.application.commands.messaging.send_message_facade import (
    SendMessageFacadeCommand,
)
from app.application.ports.persistence.models import GroupCreationIntent
from app.application.services.outbox_publisher import OutboxPublisher
from app.domain.aggregates.group_dialog import GroupDialog
from app.domain.clock import utc_now
from app.infrastructure.bootstrap.messaging import MessageWrites
from app.infrastructure.messaging.command_execution import CassandraCommandExecution
from app.infrastructure.messaging.kafka_commands import (
    COMMAND_PRODUCER,
    ReceiptEnvelope,
)
from app.infrastructure.persistence.cassandra.driver.async_session import (
    AsyncCassandraSession,
)
from app.infrastructure.persistence.cassandra.repositories.group_commands import (
    CassandraGroupCommands,
)


@pytest.mark.asyncio
async def test_kafka_receipt_does_not_occupy_http_command_identity(
    cassandra_session,
) -> None:
    session = AsyncCassandraSession(cassandra_session)
    author, reader = uuid7(), uuid7()
    group = GroupDialog.create(
        title="Receipt scope", owner_id=author, initial_members=[reader]
    )
    journal = CassandraGroupCommands(session)
    await journal.create_or_get_group(
        group,
        command_id=group.id,
        intent=GroupCreationIntent(author, group.title, frozenset({reader}), None),
    )
    writes = MessageWrites(session)
    sent = await writes.send_message(
        SendMessageFacadeCommand(
            dialog_id=group.id,
            actor_id=author,
            client_message_id=uuid7(),
            text="Receipt text",
        )
    )
    command_id = uuid7()
    receipt = ReceiptEnvelope.model_validate(
        {
            "commandId": str(command_id),
            "commandType": "receipt.advance.v1",
            "schemaVersion": 1,
            "issuedAt": utc_now().isoformat(),
            "producer": COMMAND_PRODUCER,
            "correlationId": str(uuid7()),
            "payload": {
                "userId": str(reader),
                "dialogId": str(group.id),
                "kind": "READ",
                "throughMessageId": str(sent.message.id),
            },
        }
    )
    events = []

    async def publish(topic: str, key: str, payload: dict) -> None:
        events.append(payload)

    publisher = OutboxPublisher(writes.messages.outbox, publish)
    for _ in range(2):
        await CassandraCommandExecution(
            session, publish_result=publisher.publish_message
        )(receipt)

    assert [event["eventType"] for event in events] == ["receipt.watermark_advanced.v2"]
    assert events[0]["causationId"] == str(command_id)
    assert await journal.archived_command(group.id, command_id) is None
