from uuid import uuid7

import pytest

from app.application.commands.groups.create_group.command import (
    CreateGroupDialogCommand,
)
from app.application.commands.groups.rename import RenameGroupDialogCommand
from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.queries.dialogues.get_sync_events.query import GetSyncEventsQuery
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lost_at", ["INSERT INTO group_command_archive", "has_archived=true"]
)
async def test_lost_archive_confirmation_preserves_accepted_group_effects(
    cassandra_session, monkeypatch, lost_commit_response, lost_at
):
    owner, dialog, command_id = uuid7(), uuid7(), uuid7()

    class Identity:
        async def require_registered_many(self, user_ids):
            assert user_ids == (owner,)

    def start():
        return MessagingRuntime(
            cassandra_session, Identity(), None, CursorCodec(b"a" * 32)
        )

    runtime = start()
    await runtime.create_group(
        CreateGroupDialogCommand(actor_id=owner, command_id=dialog, title="Before")
    )
    rename = RenameGroupDialogCommand(
        actor_id=owner, dialog_id=dialog, command_id=command_id, new_title="After"
    )
    execute = cassandra_session.execute_async
    lost = False

    def interrupt_confirmation(statement, *args, **kwargs):
        nonlocal lost
        result = execute(statement, *args, **kwargs)
        if not lost and lost_at in str(statement):
            lost = True
            return lost_commit_response(result)
        return result

    with monkeypatch.context() as fault:
        fault.setattr(cassandra_session, "execute_async", interrupt_confirmation)
        with pytest.raises(StorageUnavailableError):
            await runtime.rename_group(rename)
    assert lost

    restarted = start()
    assert await restarted.messages.repair_pending() == 1
    assert await restarted.messages.repair_pending() == 0
    replay = await restarted.rename_group(rename)
    assert (replay.title, replay.version) == ("After", 2)
    page = await restarted.get_sync_events(
        GetSyncEventsQuery(
            actor_id=owner, after=0, through=None, limit=10, include_groups=True
        )
    )
    assert [item.type for item in page.items] == ["group.created", "group.renamed"]
