import asyncio
from uuid import uuid7

import httpx2
import pytest

from app.application.commands.groups.remove_member.command import (
    RemoveGroupMemberCommand,
)
from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
@pytest.mark.parametrize("replay", [False, True], ids=["new-ack", "no-op-ack"])
async def test_removal_fences_receipts_using_an_older_group_revision(
    cassandra_session, monkeypatch, replay
):
    owner, reader, group = uuid7(), uuid7(), uuid7()
    actor = owner

    class Identity:
        async def require_registered_many(self, user_ids):
            assert set(user_ids) == {owner, reader}

    runtime = MessagingRuntime(
        cassandra_session, Identity(), None, CursorCodec(b"r" * 32)
    )
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: actor
    root = "/api/v1/dialogues"
    path = f"{root}/{group}"

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        created = await client.post(
            root + "/groups",
            headers={"Idempotency-Key": str(group)},
            json={"title": "Concurrent receipts", "initialMemberIds": [str(reader)]},
        )
        assert created.status_code == 200, created.text
        sent = await client.post(
            path + "/messages",
            json={"clientMessageId": str(uuid7()), "text": "Membership is checked"},
        )
        assert sent.status_code == 200, sent.text
        message_id = sent.json()["message"]["messageId"]
        body = {"kind": "READ", "throughMessageId": message_id}
        actor = reader
        if replay:
            accepted = await client.post(path + "/receipts", json=body)
            assert accepted.status_code == 200, accepted.text

        loaded = asyncio.Event()
        release = asyncio.Event()
        commit = runtime.messages.group_receipts.try_commit

        async def wait_on_acceptance(*args, **kwargs):
            loaded.set()
            await release.wait()
            return await commit(*args, **kwargs)

        monkeypatch.setattr(
            runtime.messages.group_receipts, "try_commit", wait_on_acceptance
        )
        async with asyncio.TaskGroup() as tasks:
            pending = tasks.create_task(client.post(path + "/receipts", json=body))
            try:
                await asyncio.wait_for(loaded.wait(), timeout=10)
                await runtime.remove_group_member(
                    RemoveGroupMemberCommand(
                        actor_id=owner,
                        dialog_id=group,
                        command_id=uuid7(),
                        user_id=reader,
                    )
                )
            finally:
                release.set()
        rejected = pending.result()
        assert rejected.status_code == 404, rejected.text

        actor = owner
        readers = await client.get(f"{path}/messages/{message_id}/readers")
        assert readers.status_code == 200, readers.text
        expected = [{"readerId": str(reader), "statusVersion": 2}] if replay else []
        assert readers.json()["items"] == expected
