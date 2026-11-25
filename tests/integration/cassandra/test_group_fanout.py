from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid7

import pytest

from app.application.commands.groups.create_group.command import (
    CreateGroupDialogCommand,
)
from app.application.commands.groups.send_message.command import SendGroupMessageCommand
from app.application.exceptions.dependencies import StorageUnavailableError
from app.domain.limits import MAX_GROUP_MEMBERS
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_full_group_send_resumes_after_chunk_and_keeps_original_event_ids(
    cassandra_session, monkeypatch
):
    users = tuple(sorted(uuid7() for _ in range(MAX_GROUP_MEMBERS)))
    owner = users[0]
    dialog, key = uuid7(), uuid7()

    class Identity:
        async def require_registered_many(self, user_ids):
            assert set(user_ids) == set(users)

    def start():
        return MessagingRuntime(
            cassandra_session, Identity(), None, CursorCodec(b"s" * 32)
        )

    live = start()
    await live.create_group(
        CreateGroupDialogCommand(
            command_id=dialog,
            actor_id=owner,
            initial_member_ids=users[1:],
            title="Full group",
        )
    )
    command = SendGroupMessageCommand(
        actor_id=owner, dialog_id=dialog, client_message_id=key, text="x" * 4096
    )
    save = live.messages.outbox.save_messages
    written = {}

    async def interrupt(events):
        await save(events)
        written.update({event.id: event.payload for event in events})
        if len(written) >= 12:
            raise StorageUnavailableError("Injected after durable chunk")

    with monkeypatch.context() as fault:
        fault.setattr(live.messages.outbox, "save_messages", interrupt)
        with pytest.raises(StorageUnavailableError):
            await live.send_group(command)

    restarted = start()
    await restarted.messages.repair_pending(limit=32)
    replay = await restarted.send_group(command)
    assert replay.message.position == 1
    assert await restarted.messages.repair_pending(limit=32) == 0
    for uid in (users[0], users[1], users[-1]):
        sync = await restarted.views.sync(
            uid, after=0, through=None, limit=10, include_groups=True
        )
        assert [item.message for item in sync.items if item.message] == [replay.message]

    now = datetime.now(UTC)
    remaining = set(users)
    identities = set()
    while remaining:
        token = uuid7()
        events = await restarted.messages.outbox.claim_batch(
            owner_token=token,
            claimed_at=now,
            claim_expires_at=now + timedelta(hours=1),
            limit=128,
        )
        assert events
        for event in events:
            assert event.id not in identities
            identities.add(event.id)
            if event.id in written:
                assert event.payload == written[event.id]
            remaining.remove(UUID(event.key))
            await restarted.messages.outbox.finalize_published(
                message_id=event.id,
                owner_token=token,
                published_at=now,
            )
    assert set(written) <= identities
