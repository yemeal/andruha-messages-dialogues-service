from datetime import UTC, datetime
from uuid import uuid7

import pytest

from app.domain.aggregates.message import Message
from app.domain.aggregates.saved_dialog import SavedDialog
from app.domain.value_objects.client_message_id import ClientMessageId
from app.domain.value_objects.message_content import MessageContent
from app.domain.value_objects.message_position import MessagePosition
from app.infrastructure.persistence.cassandra.repositories.dialogues import (
    CassandraSavedDialogs,
)
from app.infrastructure.persistence.cassandra.repositories.messages import (
    CassandraMessages,
)


@pytest.mark.asyncio
async def test_completed_send_replays_with_bounded_reads_and_no_writes(
    cassandra_session, monkeypatch
):
    now = datetime.now(UTC)
    owner = uuid7()
    dialog = SavedDialog.create(user_id=owner, now=now)
    await CassandraSavedDialogs(cassandra_session).create_or_get(dialog)
    candidate = Message.create(
        dialog_id=dialog.id,
        sender_id=owner,
        client_message_id=ClientMessageId.from_uuid(uuid7()),
        content=MessageContent.from_parts(text="replay", attachments=()),
        position=MessagePosition(dialog_id=dialog.id, value=1),
        now=now,
    )
    accepted = await CassandraMessages(cassandra_session).save_message(
        candidate, idempotency_key=candidate.send_key
    )
    calls = []
    execute = cassandra_session.execute_async

    def count(statement, *args, **kwargs):
        calls.append(statement.query_string.split()[0])
        return execute(statement, *args, **kwargs)

    monkeypatch.setattr(cassandra_session, "execute_async", count)
    result = await CassandraMessages(cassandra_session).get_by_send_key(
        candidate.send_key
    )
    assert result == accepted
    assert 1 <= len(calls) <= 4
    assert set(calls) == {"SELECT"}
