import asyncio
from unittest.mock import AsyncMock
from uuid import uuid7

import pytest

from app.application.commands.messaging.send_message_facade import (
    SendMessageFacadeCommand,
)
from app.application.ports.persistence.models import GroupCreationIntent
from app.application.services.outbox_publisher import OutboxPublisher
from app.domain.aggregates.direct_dialog import DirectDialog
from app.domain.aggregates.group_dialog import GroupDialog
from app.domain.clock import utc_now
from app.domain.value_objects.client_message_id import ClientMessageId
from app.domain.value_objects.direct_participants import DirectParticipants
from app.domain.value_objects.message_send_key import MessageSendKey
from app.infrastructure.bootstrap.messaging import MessageWrites
from app.infrastructure.messaging.command_execution import CassandraCommandExecution
from app.infrastructure.messaging.kafka_commands import (
    COMMAND_PRODUCER,
    CommandEnvelope,
    ReceiptEnvelope,
    SendEnvelope,
)
from app.infrastructure.persistence.cassandra.driver.async_session import (
    AsyncCassandraSession,
)
from app.infrastructure.persistence.cassandra.repositories.command_rejections import (
    CassandraCommandRejections,
)
from app.infrastructure.persistence.cassandra.repositories.dialogues import (
    CassandraDirectDialogs,
)
from app.infrastructure.persistence.cassandra.repositories.group_commands import (
    CassandraGroupCommands,
)
from app.infrastructure.persistence.cassandra.repositories.messages import (
    CassandraMessages,
)


async def _publish_result(
    session: AsyncCassandraSession, command: CommandEnvelope
) -> list[dict]:
    publish = AsyncMock()
    relay = OutboxPublisher(CassandraMessages(session).outbox, publish)
    async with asyncio.timeout(8), asyncio.TaskGroup() as tasks:
        processing = tasks.create_task(CassandraCommandExecution(session)(command))
        while not processing.done():
            await relay.publish_batch()
            await asyncio.sleep(0.05)
    return [call.args[2] for call in publish.call_args_list]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("is_group", "event_type"),
    [(False, "receipt.watermark_advanced.v1"), (True, "receipt.watermark_advanced.v2")],
)
async def test_read_replay_preserves_accepted_event(
    cassandra_session, is_group: bool, event_type: str
) -> None:
    session = AsyncCassandraSession(cassandra_session)
    author, reader = uuid7(), uuid7()
    if is_group:
        dialog = GroupDialog.create(
            title="Kafka receipt", owner_id=author, initial_members=[reader]
        )
        await CassandraGroupCommands(session).create_or_get_group(
            dialog,
            command_id=dialog.id,
            intent=GroupCreationIntent(author, dialog.title, frozenset({reader}), None),
        )
    else:
        dialog = DirectDialog.create(
            participants=DirectParticipants.from_user_ids(author, reader)
        )
        await CassandraDirectDialogs(session).create_or_get(dialog)
    writes = MessageWrites(session)
    sent = await writes.send_message(
        SendMessageFacadeCommand(
            dialog_id=dialog.id,
            actor_id=author,
            client_message_id=uuid7(),
            text="Read this",
        )
    )
    await OutboxPublisher(writes.messages.outbox, AsyncMock()).publish_batch()
    receipt = ReceiptEnvelope.model_validate(
        {
            "commandId": str(uuid7()),
            "commandType": "receipt.advance.v1",
            "schemaVersion": 1,
            "issuedAt": utc_now().isoformat(),
            "producer": COMMAND_PRODUCER,
            "correlationId": str(uuid7()),
            "payload": {
                "userId": str(reader),
                "dialogId": str(dialog.id),
                "kind": "READ",
                "throughMessageId": str(sent.message.id),
            },
        }
    )

    (event,) = await _publish_result(session, receipt)
    assert event["eventType"] == event_type
    assert event["payload"]["targetUserId"] == str(author)
    assert event["causationId"] == str(receipt.command_id)
    assert event["correlationId"] == str(receipt.correlation_id)
    assert await _publish_result(session, receipt) == []


@pytest.mark.asyncio
async def test_send_rejection_is_replayed_even_after_dialog_creation(
    cassandra_session,
) -> None:
    session = AsyncCassandraSession(cassandra_session)
    author, reader, client_id, dialog_id = (uuid7() for _ in range(4))
    send = SendEnvelope.model_validate(
        {
            "commandId": str(uuid7()),
            "commandType": "message.send.v1",
            "schemaVersion": 1,
            "issuedAt": utc_now().isoformat(),
            "producer": COMMAND_PRODUCER,
            "correlationId": str(uuid7()),
            "payload": {
                "userId": str(author),
                "dialogId": str(dialog_id),
                "clientMessageId": str(client_id),
                "text": "Missing dialog",
                "attachmentIds": [],
            },
        }
    )
    (event,) = await _publish_result(session, send)
    assert event["eventType"] == "message.rejected.v1"
    assert event["causationId"] == str(send.command_id)
    assert event["correlationId"] == str(send.correlation_id)
    assert event["payload"]["code"] == "dialog.not_found"

    await CassandraDirectDialogs(session).create_or_get(
        DirectDialog.create(
            participants=DirectParticipants.from_user_ids(author, reader),
            dialog_id=dialog_id,
        )
    )
    assert await _publish_result(session, send) == []
    rejected = await CassandraCommandRejections(session).get(send.command_id)
    assert rejected is not None and rejected.event is not None
    assert str(rejected.event.id) == event["eventId"]
    key = MessageSendKey(
        sender_id=author, client_message_id=ClientMessageId.from_uuid(client_id)
    )
    assert await CassandraMessages(session).get_by_send_key(key) is None
