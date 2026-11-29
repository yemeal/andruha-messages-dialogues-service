import asyncio
import json
from uuid import uuid7

import httpx2
import pytest

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_edit_delayed_after_acceptance_returns_tombstone_after_delete(
    cassandra_session, monkeypatch
):
    author = uuid7()
    root = "/api/v1/dialogues"

    class Identity:
        async def require_registered(self, user_id):
            assert user_id == author

    runtime = MessagingRuntime(
        cassandra_session, Identity(), None, CursorCodec(b"c" * 32)
    )
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: author
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        created = await client.post(root + "/saved")
        assert created.status_code == 201
        dialog_id = created.json()["dialog"]["dialogId"]
        dialog = f"{root}/{dialog_id}"
        sent = await client.post(
            dialog + "/messages",
            json={"text": "original", "clientMessageId": str(uuid7())},
        )
        assert sent.status_code == 200
        point = dialog + "/messages/" + sent.json()["message"]["messageId"]
        reached_projection = asyncio.Event()
        release = asyncio.Event()
        execute = runtime.session.execute

        async def hold_edit_projection(query, params=(), **kwargs):
            if (
                "UPDATE message_history SET payload" in str(query)
                and json.loads(params[0])["version"] == 2
            ):
                reached_projection.set()
                await asyncio.wait_for(release.wait(), timeout=10)
            return await execute(query, params, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(runtime.session, "execute", hold_edit_projection)
            editing = asyncio.create_task(
                client.patch(
                    point,
                    headers={"Idempotency-Key": str(uuid7()), "If-Match": '"1"'},
                    json={"text": "private revision"},
                )
            )
            try:
                await asyncio.wait_for(reached_projection.wait(), timeout=10)
                deleted = await client.delete(
                    point, headers={"Idempotency-Key": str(uuid7())}
                )
            finally:
                release.set()
                edited = await editing
        assert deleted.status_code == edited.status_code == 200
        tombstone = deleted.json()
        assert tombstone["isDeleted"] and tombstone["version"] == 3
        assert edited.json() == tombstone
        view = {"messageView": "tombstones-v1"}
        assert (await client.get(point, params=view)).json() == tombstone
        assert (await client.get(dialog, params=view)).json()[
            "lastMessage"
        ] == tombstone
