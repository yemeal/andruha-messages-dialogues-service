from datetime import UTC, datetime
from uuid import uuid7

import pytest

from app.application.commands.messaging.send_message_facade import (
    SendMessageFacadeCommand,
)
from app.domain.aggregates.direct_dialog import DirectDialog
from app.domain.value_objects.client_message_id import ClientMessageId
from app.domain.value_objects.direct_participants import DirectParticipants
from app.domain.value_objects.message_send_key import MessageSendKey
from app.infrastructure.persistence.cassandra.repositories.dialogues import (
    CassandraDirectDialogs,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("first_transport", ["http", "kafka"])
async def test_kafka_retry_preserves_the_first_send_envelopes(
    cassandra_session, first_transport
) -> None:
    from app.application.events.origin import CommandOrigin
    from app.infrastructure.bootstrap.messaging import MessageWrites

    sender, recipient = uuid7(), uuid7()
    dialog = DirectDialog.create(
        participants=DirectParticipants.from_user_ids(sender, recipient),
        now=datetime(2026, 11, 30, tzinfo=UTC),
    )
    await CassandraDirectDialogs(cassandra_session).create_or_get(dialog)
    client_id = uuid7()
    key = MessageSendKey(
        sender_id=sender, client_message_id=ClientMessageId.from_uuid(client_id)
    )
    request = SendMessageFacadeCommand(
        dialog_id=dialog.id,
        actor_id=sender,
        client_message_id=client_id,
        text="Одна отправка",
    )
    origin = CommandOrigin(command_id=uuid7(), correlation_id=uuid7())
    first = MessageWrites(
        cassandra_session, origin=origin if first_transport == "kafka" else None
    )
    accepted = await first.send_message(request)
    event_ids = await first.messages.send_event_ids(dialog.id, key)
    assert len(event_ids) == 2
    retry = MessageWrites(
        cassandra_session,
        origin=CommandOrigin(command_id=uuid7(), correlation_id=uuid7()),
    )
    assert await retry.send_message(request) == accepted
    assert await retry.messages.send_event_ids(dialog.id, key) == event_ids
    for event_id in event_ids:
        event = await retry.messages.outbox.get(event_id)
        assert event is not None
        assert event.payload["eventId"] == str(event_id)
        if first_transport == "kafka":
            assert event.payload["correlationId"] == str(origin.correlation_id)
            assert event.payload["causationId"] == str(origin.command_id)
        else:
            assert event.payload["correlationId"] == str(client_id)
            assert "causationId" not in event.payload
