from uuid import uuid7

import pytest

from app.application.commands.groups.create_group.command import (
    CreateGroupDialogCommand,
)
from app.application.commands.groups.edit_message.command import EditMessageTextCommand
from app.application.commands.groups.rename import RenameGroupDialogCommand
from app.application.commands.groups.send_message.command import SendGroupMessageCommand
from app.application.exceptions.dependencies import StorageUnavailableError
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.persistence.cassandra.limits import GROUP_READ_CONCURRENCY
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
@pytest.mark.parametrize("event_type", ["group.renamed", "message.edited.v1"])
async def test_cold_repair_resumes_fanout_after_the_confirmed_chunk(
    cassandra_session, monkeypatch, event_type
):
    members = tuple(sorted(uuid7() for _ in range(GROUP_READ_CONCURRENCY + 1)))
    owner, *peers = members
    dialog, command_id = uuid7(), uuid7()

    class Identity:
        async def require_registered_many(self, user_ids):
            assert set(user_ids) == set(members)

    def start():
        return MessagingRuntime(
            cassandra_session, Identity(), None, CursorCodec(b"f" * 32)
        )

    runtime = start()
    await runtime.create_group(
        CreateGroupDialogCommand(
            actor_id=owner,
            command_id=dialog,
            title="Before",
            initial_member_ids=tuple(peers),
        )
    )
    sent = await runtime.send_group(
        SendGroupMessageCommand(
            actor_id=owner, dialog_id=dialog, client_message_id=uuid7(), text="Before"
        )
    )
    append = runtime.views.journal.append
    completed = set()

    async def interrupt_last_chunk(user_id, change):
        if change.event_type == event_type:
            if user_id == members[-1]:
                raise StorageUnavailableError("Test interruption after first chunk")
            completed.add(user_id)
        return await append(user_id, change)

    with monkeypatch.context() as fault:
        fault.setattr(runtime.views.journal, "append", interrupt_last_chunk)
        with pytest.raises(StorageUnavailableError):
            if event_type == "group.renamed":
                await runtime.rename_group(
                    RenameGroupDialogCommand(
                        actor_id=owner,
                        dialog_id=dialog,
                        command_id=command_id,
                        new_title="After",
                    )
                )
            else:
                await runtime.edit_message(
                    EditMessageTextCommand(
                        actor_id=owner,
                        dialog_id=dialog,
                        command_id=command_id,
                        message_id=sent.message.id,
                        expected_version=1,
                        new_text="After",
                    )
                )
    assert completed == set(members[:-1])

    restarted = start()
    append = restarted.views.journal.append
    retried = []

    async def record_recovery(user_id, change):
        if change.event_type == event_type:
            retried.append(user_id)
        return await append(user_id, change)

    monkeypatch.setattr(restarted.views.journal, "append", record_recovery)
    assert await restarted.messages.repair_pending() == 1
    assert retried == [members[-1]]
