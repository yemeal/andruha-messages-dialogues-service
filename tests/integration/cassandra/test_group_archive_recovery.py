from uuid import uuid7

import pytest

from app.application.commands.groups.add_member.command import AddGroupMemberCommand
from app.application.commands.groups.create_group.command import (
    CreateGroupDialogCommand,
)
from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.queries.dialogues.get_sync_events.query import GetSyncEventsQuery
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lost_at", ["INSERT INTO group_command_archive", "has_archived=true"]
)
async def test_retry_after_archive_or_retirement_loses_its_response(
    cassandra_session, monkeypatch, lost_commit_response, lost_at
):
    owner, group_id, first_member, second_member = (uuid7() for _ in range(4))

    class Identity:
        async def require_registered_many(self, user_ids):
            assert user_ids == (owner,)

        async def require_registered(self, user_id):
            assert user_id in (first_member, second_member)

    def start():
        runtime = MessagingRuntime(
            cassandra_session, Identity(), None, CursorCodec(b"a" * 32)
        )
        monkeypatch.setattr(runtime.groups, "_max_working_commands", 1)
        return runtime

    runtime = start()
    await runtime.create_group(
        CreateGroupDialogCommand(actor_id=owner, command_id=group_id, title="Repair")
    )
    first, second = (
        AddGroupMemberCommand(
            dialog_id=group_id, actor_id=owner, user_id=member, command_id=uuid7()
        )
        for member in (first_member, second_member)
    )
    accepted = await runtime.add_group_member(first)
    assert set(accepted.members) == {owner, first_member}
    native = cassandra_session.execute_async
    dropped = False

    def lose_once(statement, *args, **kwargs):
        nonlocal dropped
        future = native(statement, *args, **kwargs)
        if not dropped and lost_at in str(statement):
            dropped = True
            return lost_commit_response(future)
        return future

    with monkeypatch.context() as fault:
        fault.setattr(cassandra_session, "execute_async", lose_once)
        with pytest.raises(StorageUnavailableError):
            await runtime.add_group_member(second)
    assert dropped
    restarted = start()
    current = await restarted.groups.get_by_id(group_id)
    assert current is not None
    assert current.dialog.members == {owner, first_member, second_member}
    assert await restarted.messages.repair_pending() == 1
    assert await restarted.messages.repair_pending() == 0
    assert await restarted.add_group_member(first) == accepted
    assert set((await restarted.add_group_member(second)).members) == {
        owner,
        first_member,
        second_member,
    }
    assert await restarted.add_group_member(first) == accepted
    page = await restarted.get_sync_events(
        GetSyncEventsQuery(
            actor_id=owner, after=0, through=None, limit=10, include_groups=True
        )
    )
    assert [item.type for item in page.items] == [
        "group.created",
        "group.members_changed",
        "group.members_changed",
    ]
