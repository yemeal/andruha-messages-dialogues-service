import asyncio
from uuid import uuid7

import httpx2
import pytest

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
@pytest.mark.parametrize("opponent", ["edit", "removal"])
async def test_group_edit_checks_version_and_membership_at_acceptance(
    cassandra_session, monkeypatch, opponent
):
    owner, author, dialog_id = uuid7(), uuid7(), uuid7()
    actor = owner
    root = "/api/v1/dialogues"
    dialog = f"{root}/{dialog_id}"

    class Identity:
        async def require_registered_many(self, user_ids):
            assert set(user_ids) == {owner, author}

    runtime = MessagingRuntime(
        cassandra_session, Identity(), None, CursorCodec(b"c" * 32)
    )
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: actor
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        created = await client.post(
            root + "/groups",
            headers={"Idempotency-Key": str(dialog_id)},
            json={"title": "Concurrent changes", "initialMemberIds": [str(author)]},
        )
        assert created.status_code == 200
        actor = author
        sent = await client.post(
            dialog + "/messages",
            json={"text": "before", "clientMessageId": str(uuid7())},
        )
        assert sent.status_code == 200
        point = dialog + "/messages/" + sent.json()["message"]["messageId"]
        execute = runtime.session.execute
        ready = asyncio.Event()
        release = asyncio.Event()
        barrier = asyncio.Barrier(2)

        async def delay_edit(query, params=(), **kwargs):
            if "INSERT INTO canonical_rows" in str(query) and "message_edit" in params:
                if opponent == "edit":
                    await asyncio.wait_for(barrier.wait(), timeout=10)
                else:
                    ready.set()
                    await asyncio.wait_for(release.wait(), timeout=10)
            return await execute(query, params, **kwargs)

        def edit(text):
            return client.patch(
                point,
                headers={"Idempotency-Key": str(uuid7()), "If-Match": '"1"'},
                json={"text": text},
            )

        with monkeypatch.context() as fault:
            fault.setattr(runtime.session, "execute", delay_edit)
            if opponent == "edit":
                results = await asyncio.gather(edit("first"), edit("second"))
                assert sorted(result.status_code for result in results) == [200, 412]
                winner = next(result.json() for result in results if result.is_success)
                assert winner["version"] == 2
                assert (await client.get(point)).json() == winner
            else:
                pending = asyncio.create_task(edit("after exclusion"))
                try:
                    await asyncio.wait_for(ready.wait(), timeout=10)
                    actor = owner
                    removed = await client.delete(
                        f"{dialog}/members/{author}",
                        headers={"Idempotency-Key": str(uuid7())},
                    )
                finally:
                    release.set()
                    result = await pending
                assert removed.status_code == 204
                assert result.status_code == 404
                assert (await client.get(point)).json() == sent.json()["message"]
