from uuid import uuid7

import pytest

from app.application.commands.groups.add_member.command import AddGroupMemberCommand
from app.application.commands.groups.create_group.command import (
    CreateGroupDialogCommand,
)
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_membership_survives_archive_and_restart(cassandra_session, monkeypatch):
    group_id, owner, first_member, last_member = (uuid7() for _ in range(4))

    class Identity:
        async def require_registered_many(self, user_ids):
            assert user_ids == (owner,)

        async def require_registered(self, user_id):
            assert user_id in (first_member, last_member)

    def start():
        runtime = MessagingRuntime(
            cassandra_session, Identity(), None, CursorCodec(b"a" * 32)
        )
        monkeypatch.setattr(runtime.groups, "_max_working_commands", 1)
        return runtime

    runtime = start()
    await runtime.create_group(
        CreateGroupDialogCommand(actor_id=owner, command_id=group_id, title="Archive")
    )
    first = AddGroupMemberCommand(
        dialog_id=group_id, actor_id=owner, user_id=first_member, command_id=uuid7()
    )
    last = AddGroupMemberCommand(
        dialog_id=group_id, actor_id=owner, user_id=last_member, command_id=uuid7()
    )
    first_result = await runtime.add_group_member(first)
    assert set(first_result.members) == {owner, first_member}
    archive = await runtime.session.execute(
        "SELECT command_id FROM group_command_archive WHERE dialog_id=%s AND command_id=%s",
        (group_id, first.command_id),
    )
    assert archive.one() is not None
    last_result = await runtime.add_group_member(last)
    assert set(last_result.members) == {owner, first_member, last_member}

    restarted = start()
    assert await restarted.add_group_member(first) == first_result
    assert await restarted.add_group_member(last) == last_result
    current = await restarted.groups.get_by_id(group_id)
    assert current is not None
    assert current.dialog.members == {owner, first_member, last_member}
