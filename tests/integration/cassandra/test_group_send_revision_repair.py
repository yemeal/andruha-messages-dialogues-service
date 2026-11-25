from uuid import uuid7

import pytest
from cassandra import OperationTimedOut

from app.application.commands.groups.create_group.command import (
    CreateGroupDialogCommand,
)
from app.application.commands.groups.rename import RenameGroupDialogCommand
from app.application.commands.groups.send_message.command import SendGroupMessageCommand
from app.application.exceptions.dependencies import StorageUnavailableError
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_worker_keeps_send_discoverable_during_revision_change(
    cassandra_session, monkeypatch
):
    owner, dialog = uuid7(), uuid7()

    class Identity:
        async def require_registered_many(self, users):
            assert set(users) == {owner}

    def start():
        return MessagingRuntime(
            cassandra_session, Identity(), None, CursorCodec(b"x" * 32)
        )

    runtime = start()
    await runtime.create_group(
        CreateGroupDialogCommand(command_id=dialog, actor_id=owner, title="Initial")
    )
    send = SendGroupMessageCommand(
        actor_id=owner, dialog_id=dialog, client_message_id=uuid7(), text="Pending"
    )
    execute = cassandra_session.execute_async

    def lose_send(query, *args, **kwargs):
        if "INSERT INTO canonical_rows" in str(query) and "'send'" in str(query):
            raise OperationTimedOut()
        return execute(query, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(cassandra_session, "execute_async", lose_send)
        with pytest.raises(StorageUnavailableError):
            await runtime.send_group(send)
    await runtime.rename_group(
        RenameGroupDialogCommand(
            actor_id=owner, dialog_id=dialog, command_id=uuid7(), new_title="Changed"
        )
    )
    worker = start()
    (pending,) = await worker.messages.work.pending(limit=32)
    enqueue = worker.messages.work.enqueue

    async def interrupt_new_attempt(key, payload):
        if key != pending.row_key.removeprefix("task:"):
            raise StorageUnavailableError("Recovery queue unavailable")
        await enqueue(key, payload)

    with monkeypatch.context() as fault:
        fault.setattr(worker.messages.work, "enqueue", interrupt_new_attempt)
        with pytest.raises(StorageUnavailableError):
            await worker.messages.repair_pending(limit=32)

    restarted = start()
    await restarted.messages.repair_pending(limit=32)
    history, through = await restarted.messages.history(
        dialog, after=0, through=None, limit=5
    )
    assert through == 1
    assert [message.text_value for message in history] == ["Pending"]
