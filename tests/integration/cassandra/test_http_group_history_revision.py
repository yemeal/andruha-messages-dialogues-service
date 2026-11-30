from uuid import uuid7

import httpx2
import pytest

from app.application.commands.groups.add_member.command import AddGroupMemberCommand
from app.application.commands.groups.create_group.command import (
    CreateGroupDialogCommand,
)
from app.application.commands.groups.remove_member.command import (
    RemoveGroupMemberCommand,
)
from app.application.commands.groups.send_message.command import SendGroupMessageCommand
from app.application.commands.messaging.delete_message.command import (
    DeleteMessageCommand,
)
from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_history_checks_membership_on_the_revision_it_reads(
    cassandra_session, monkeypatch
):
    owner, reader, group = uuid7(), uuid7(), uuid7()

    class Identity:
        async def require_registered_many(self, user_ids):
            assert set(user_ids) == {owner, reader}

        async def require_registered(self, user_id):
            assert user_id == reader

    runtime = MessagingRuntime(
        cassandra_session, Identity(), None, CursorCodec(b"h" * 32)
    )
    await runtime.create_group(
        CreateGroupDialogCommand(
            actor_id=owner, command_id=group, title="Race", initial_member_ids=(reader,)
        )
    )
    history = runtime.messages.history
    crossed_membership_change = False

    async def overlap_history(dialog_id, **kwargs):
        nonlocal crossed_membership_change
        if crossed_membership_change:
            return await history(dialog_id, **kwargs)
        crossed_membership_change = True
        await runtime.remove_group_member(
            RemoveGroupMemberCommand(
                actor_id=owner, dialog_id=group, command_id=uuid7(), user_id=reader
            )
        )
        sent = await runtime.send_group(
            SendGroupMessageCommand(
                actor_id=owner,
                dialog_id=group,
                client_message_id=uuid7(),
                text="Sent and deleted during the reader's absence",
            )
        )
        try:
            return await history(dialog_id, **kwargs)
        finally:
            await runtime.delete_message(
                DeleteMessageCommand(
                    actor_id=owner,
                    dialog_id=group,
                    command_id=uuid7(),
                    message_id=sent.message.id,
                )
            )
            await runtime.add_group_member(
                AddGroupMemberCommand(
                    actor_id=owner, dialog_id=group, command_id=uuid7(), user_id=reader
                )
            )

    monkeypatch.setattr(runtime.messages, "history", overlap_history)
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: reader
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        response = await client.get(
            f"/api/v1/dialogues/{group}/messages",
            params={"messageView": "tombstones-v1"},
        )
        assert response.status_code == 200
        (item,) = response.json()["items"]
        assert item["isDeleted"] and item["version"] == 2
        assert "text" not in item
