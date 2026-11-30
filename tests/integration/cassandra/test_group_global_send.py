import asyncio
from datetime import UTC, datetime
from uuid import uuid7

import pytest

from app.application.commands.groups.create_group.command import (
    CreateGroupDialogCommand,
)
from app.application.commands.groups.send_message.command import SendGroupMessageCommand
from app.application.exceptions.groups import MessageSendConflictError
from app.domain.aggregates.direct_dialog import DirectDialog
from app.domain.aggregates.message import Message
from app.domain.aggregates.saved_dialog import SavedDialog
from app.domain.value_objects.client_message_id import ClientMessageId
from app.domain.value_objects.direct_participants import DirectParticipants
from app.domain.value_objects.message_content import MessageContent
from app.domain.value_objects.message_position import MessagePosition
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_one_global_send_winner_for_three_dialog_kinds_across_month_and_restart(
    cassandra_session,
):
    owner, peer, group_id = uuid7(), uuid7(), uuid7()
    january, february = (
        datetime(2027, 1, 31, 23, 59, tzinfo=UTC),
        datetime(2027, 2, 1, tzinfo=UTC),
    )

    class Identity:
        async def require_registered_many(self, user_ids):
            assert set(user_ids) == {owner, peer}

    def start():
        return MessagingRuntime(
            cassandra_session, Identity(), None, CursorCodec(b"g" * 32)
        )

    runtime = start()
    await runtime.create_group(
        CreateGroupDialogCommand(
            command_id=group_id,
            actor_id=owner,
            title="Race",
            initial_member_ids=(peer,),
        )
    )
    direct = DirectDialog.create(
        participants=DirectParticipants.from_user_ids(owner, peer), now=january
    )
    saved = SavedDialog.create(user_id=owner, now=january)
    await runtime.direct.create_or_get(direct)
    await runtime.saved.create_or_get(saved)
    client_id = ClientMessageId.from_uuid(uuid7())
    candidates = [
        Message.create(
            dialog_id=dialog,
            sender_id=owner,
            client_message_id=client_id,
            content=MessageContent.from_parts(text="one", attachments=()),
            position=MessagePosition(dialog_id=dialog, value=1),
            now=january,
        )
        for dialog in (direct.id, saved.id, group_id)
    ]

    async def save(adapter, message):
        return await adapter.messages.save_message(
            message, idempotency_key=message.send_key
        )

    results = await asyncio.gather(
        *(save(runtime, message) for message in candidates), return_exceptions=True
    )
    winners = [result for result in results if isinstance(result, Message)]
    assert len(winners) == 1
    assert sum(isinstance(result, MessageSendConflictError) for result in results) == 2
    restarted = start()
    for message in candidates:
        later = message.model_copy(update={"created_at": february, "id": uuid7()})
        if later.dialog_id == winners[0].dialog_id:
            assert await save(restarted, later) == winners[0]
        else:
            with pytest.raises(MessageSendConflictError):
                await save(restarted, later)
    start_at = await restarted.messages.get_last_position(group_id)
    sends = await asyncio.gather(
        *(
            restarted.send_group(
                SendGroupMessageCommand(
                    dialog_id=group_id,
                    actor_id=owner,
                    client_message_id=uuid7(),
                    text=f"parallel {i}",
                )
            )
            for i in range(3)
        )
    )
    assert sorted(result.message.position for result in sends) == list(
        range(start_at + 1, start_at + 4)
    )
