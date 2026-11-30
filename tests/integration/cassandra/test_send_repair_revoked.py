from uuid import uuid7

import pytest
from cassandra import OperationTimedOut

from app.application.commands.dialogues.create_saved.command import (
    CreateSavedDialogCommand,
)
from app.application.commands.groups.create_group.command import (
    CreateGroupDialogCommand,
)
from app.application.commands.groups.remove_member.command import (
    RemoveGroupMemberCommand,
)
from app.application.exceptions.dependencies import StorageUnavailableError
from app.domain.aggregates.message import Message
from app.domain.clock import utc_now
from app.domain.value_objects.client_message_id import ClientMessageId
from app.domain.value_objects.message_content import MessageContent
from app.domain.value_objects.message_position import MessagePosition
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_legacy_repair_task_for_excluded_sender_does_not_stop_other_work(
    cassandra_session, monkeypatch
):
    owner, member, group = uuid7(), uuid7(), uuid7()

    class Identity:
        async def require_registered_many(self, user_ids):
            assert set(user_ids) == {owner, member}

        async def require_registered(self, user_id):
            assert user_id == owner

    def start():
        return MessagingRuntime(
            cassandra_session, Identity(), None, CursorCodec(b"r" * 32)
        )

    runtime = start()
    await runtime.create_group(
        CreateGroupDialogCommand(
            actor_id=owner,
            command_id=group,
            title="Repair",
            initial_member_ids=(member,),
        )
    )
    saved = (
        await runtime.create_saved(CreateSavedDialogCommand(actor_id=owner))
    ).dialog.id
    execute = cassandra_session.execute_async

    def stop_before_acceptance(query, *args, **kwargs):
        if "INSERT INTO canonical_rows" in str(query) and "'send'" in str(query):
            raise OperationTimedOut()
        return execute(query, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(cassandra_session, "execute_async", stop_before_acceptance)
        for dialog_id, sender_id in ((group, member), (saved, owner)):
            message = Message.create(
                dialog_id=dialog_id,
                sender_id=sender_id,
                client_message_id=ClientMessageId.from_uuid(uuid7()),
                content=MessageContent.from_parts(text="Queued", attachments=()),
                position=MessagePosition(dialog_id=dialog_id, value=1),
                now=utc_now(),
            )
            # Older runtimes could enqueue group work without a revision suffix.
            with pytest.raises(StorageUnavailableError):
                await runtime.messages.save_message(
                    message, idempotency_key=message.send_key
                )

    await runtime.remove_group_member(
        RemoveGroupMemberCommand(
            actor_id=owner, dialog_id=group, command_id=uuid7(), user_id=member
        )
    )
    restarted = start()
    await restarted.messages.repair_pending()

    assert await restarted.messages.history(group, after=0, through=None, limit=1) == (
        (),
        0,
    )
    pending, upper = await restarted.messages.history(
        saved, after=0, through=None, limit=1
    )
    assert (pending[0].text_value, upper) == ("Queued", 1)
    assert await restarted.messages.repair_pending() == 0
