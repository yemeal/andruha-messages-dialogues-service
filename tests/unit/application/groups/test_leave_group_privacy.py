import pytest

from app.application.commands.groups.leave_group.command import LeaveGroupCommand
from app.application.commands.groups.leave_group.handler import LeaveGroupHandler


@pytest.mark.asyncio
async def test_leave_and_its_replay_return_no_group_snapshot(groups, bob_id, clock):
    from uuid import uuid7

    handler = LeaveGroupHandler(groups=groups, clock=clock.now)
    command = LeaveGroupCommand(
        actor_id=bob_id, dialog_id=groups.current.dialog.id, command_id=uuid7()
    )
    assert await handler(command) is None
    assert await handler(command) is None
    assert bob_id not in groups.current.dialog
