from uuid import uuid7

import pytest

from app.application.commands.groups.create_group.command import (
    CreateGroupDialogCommand,
)
from app.application.exceptions.dependencies import ProjectionUnavailableError
from app.application.exceptions.dialogues import DialogProjectionsIncompleteError
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.persistence.cassandra.limits import GROUP_READ_CONCURRENCY
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_group_creation_recovery_skips_confirmed_member_cards(
    cassandra_session, monkeypatch
):
    members = tuple(sorted(uuid7() for _ in range(GROUP_READ_CONCURRENCY + 1)))
    owner, *peers = members

    class Identity:
        async def require_registered_many(self, user_ids):
            assert set(user_ids) == set(members)

    def start():
        return MessagingRuntime(
            cassandra_session, Identity(), None, CursorCodec(b"f" * 32)
        )

    command = CreateGroupDialogCommand(
        actor_id=owner,
        command_id=uuid7(),
        title="Resume creation",
        initial_member_ids=tuple(peers),
    )
    runtime = start()
    ensure = runtime.views.ensure_for_user
    completed = set()

    async def interrupt_last_card(user_id, group):
        if user_id == members[-1]:
            raise ProjectionUnavailableError("Test interruption after first batch")
        await ensure(user_id, group)
        completed.add(user_id)

    with monkeypatch.context() as fault:
        fault.setattr(runtime.views, "ensure_for_user", interrupt_last_card)
        with pytest.raises(DialogProjectionsIncompleteError) as failed:
            await runtime.create_group(command)
    assert failed.value.user_id == members[-1]
    assert completed == set(members[:-1])

    restarted = start()
    ensure = restarted.views.ensure_for_user
    retried = []

    async def record_recovery(user_id, group):
        await ensure(user_id, group)
        retried.append(user_id)

    monkeypatch.setattr(restarted.views, "ensure_for_user", record_recovery)
    assert await restarted.messages.repair_pending() == 1
    assert retried == [members[-1]]
    assert (await restarted.create_group(command)).dialog.id == command.command_id
    assert retried == [members[-1]]
