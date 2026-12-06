from uuid import uuid7

import pytest

from app.application.commands.groups.create_group.command import (
    CreateGroupDialogCommand,
)
from app.application.commands.groups.send_message.command import SendGroupMessageCommand
from app.application.queries.dialogues.get_dialog_by_id.query import GetDialogByIdQuery
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_group_detail_keeps_profile_results_when_message_activity_advances(
    cassandra_session,
):
    owner, peer, dialog_id = uuid7(), uuid7(), uuid7()

    class RegisteredUsers:
        async def require_registered_many(self, user_ids):
            assert set(user_ids) == {owner, peer}

    class Profiles:
        calls = 0

        async def read(self, members, viewer_credential):
            assert set(members) == {owner, peer}
            assert viewer_credential == "Bearer viewer"
            self.calls += 1
            if self.calls == 1:
                await runtime.send_group(
                    SendGroupMessageCommand(
                        actor_id=owner,
                        dialog_id=dialog_id,
                        client_message_id=uuid7(),
                        text="While profiles load",
                    )
                )
            return ()

    profiles = Profiles()
    runtime = MessagingRuntime(
        cassandra_session, RegisteredUsers(), None, CursorCodec(b"p" * 32), profiles
    )
    await runtime.create_group(
        CreateGroupDialogCommand(
            command_id=dialog_id,
            actor_id=owner,
            initial_member_ids=(peer,),
            title="Active group",
        )
    )
    detail = await runtime.get_dialog_by_id.detail(
        GetDialogByIdQuery(actor_id=owner, dialog_id=dialog_id),
        viewer_credential="Bearer viewer",
    )
    assert detail.dialog.last_position == 1
    assert set(detail.dialog.participant_ids) == {owner, peer}
    assert profiles.calls == 1
