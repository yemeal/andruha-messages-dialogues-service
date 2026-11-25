import asyncio
from uuid import uuid7

import pytest

from app.application.commands.groups.create_group.command import (
    CreateGroupDialogCommand,
)
from app.application.commands.groups.remove_member.command import (
    RemoveGroupMemberCommand,
)
from app.application.commands.groups.send_message.command import SendGroupMessageCommand
from app.domain.exceptions.groups import NotGroupMemberError
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_exclusion_after_send_reservation_fences_worker_after_restart(
    cassandra_session, monkeypatch
):
    owner, peer, dialog, key = (uuid7() for _ in range(4))

    class Identity:
        async def require_registered_many(self, user_ids):
            assert set(user_ids) == {owner, peer}

    def start():
        return MessagingRuntime(
            cassandra_session, Identity(), None, CursorCodec(b"r" * 32)
        )

    runtime = start()
    await runtime.create_group(
        CreateGroupDialogCommand(
            actor_id=owner, command_id=dialog, title="Race", initial_member_ids=(peer,)
        )
    )
    reserved, resume = asyncio.Event(), asyncio.Event()
    execute = runtime.session.execute

    async def pause_at_reservation(statement, *args, **kwargs):
        result = await execute(statement, *args, **kwargs)
        if "INSERT INTO message_sends" in str(statement):
            reserved.set()
            await resume.wait()
        return result

    with monkeypatch.context() as barrier:
        barrier.setattr(runtime.session, "execute", pause_at_reservation)
        sending = asyncio.create_task(
            runtime.send_group(
                SendGroupMessageCommand(
                    actor_id=peer,
                    dialog_id=dialog,
                    client_message_id=key,
                    text="Excluded",
                )
            )
        )
        try:
            await asyncio.wait_for(reserved.wait(), timeout=10)
            await runtime.remove_group_member(
                RemoveGroupMemberCommand(
                    actor_id=owner, dialog_id=dialog, command_id=uuid7(), user_id=peer
                )
            )
        finally:
            resume.set()
        with pytest.raises(NotGroupMemberError):
            await sending
    restarted = start()
    await restarted.messages.repair_pending(limit=32)
    assert await restarted.messages.history(
        dialog, after=0, through=None, limit=10
    ) == ((), 0)
    assert await restarted.messages.work.pending(limit=32) == ()
