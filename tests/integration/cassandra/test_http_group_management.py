from uuid import uuid7

import httpx2
import pytest

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_member_renames_group_and_previous_owner_can_leave(cassandra_session):
    owner, member, dialog = (uuid7() for _ in range(3))
    actor = owner

    class Identity:
        async def require_registered_many(self, user_ids):
            assert set(user_ids) == {owner, member}

    runtime = MessagingRuntime(
        cassandra_session, Identity(), None, CursorCodec(b"x" * 32)
    )
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: actor
    root = "/api/v1/dialogues"
    resource = f"{root}/{dialog}"
    rename_key = {"Idempotency-Key": str(uuid7())}
    transfer_key = {"Idempotency-Key": str(uuid7())}
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        created = await client.post(
            root + "/groups",
            headers={"Idempotency-Key": str(dialog)},
            json={"title": "Initial", "initialMemberIds": [str(member)]},
        )
        assert created.status_code == 200
        actor = member
        for _ in range(2):
            renamed = await client.patch(
                resource + "/group", headers=rename_key, json={"title": "New"}
            )
            assert renamed.status_code == 200
            assert renamed.json()["title"] == "New"
            assert renamed.json()["version"] == 2
        conflict = await client.patch(
            resource + "/group", headers=rename_key, json={"title": "Other"}
        )
        assert conflict.status_code == 409
        actor = owner
        for _ in range(2):
            transferred = await client.post(
                resource + "/ownership",
                headers=transfer_key,
                json={"newOwnerId": str(member)},
            )
            assert transferred.status_code == 200
            assert transferred.json()["ownerId"] == str(member)
            assert transferred.json()["version"] == 3
        assert (
            await client.post(
                resource + "/leave", headers={"Idempotency-Key": str(uuid7())}
            )
        ).status_code == 204
        replay = await client.post(
            resource + "/ownership",
            headers=transfer_key,
            json={"newOwnerId": str(member)},
        )
        assert replay.status_code == 404
