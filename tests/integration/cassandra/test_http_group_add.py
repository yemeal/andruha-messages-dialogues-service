from uuid import uuid7

import httpx2
import pytest

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_member_can_add_registered_user_once_and_new_user_sees_group(
    cassandra_session,
):
    owner, member, newcomer, stranger = (uuid7() for _ in range(4))
    actor = owner
    verified = []

    class Identity:
        async def require_registered_many(self, user_ids):
            assert set(user_ids) == {owner, member}

        async def require_registered(self, user_id):
            verified.append(user_id)

    runtime = MessagingRuntime(
        cassandra_session, Identity(), None, CursorCodec(b"x" * 32)
    )
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: actor
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        group_id = uuid7()
        created = await client.post(
            "/api/v1/dialogues/groups",
            headers={"Idempotency-Key": str(group_id)},
            json={"title": "Lab", "initialMemberIds": [str(member)]},
        )
        assert created.status_code == 200
        path = f"/api/v1/dialogues/{group_id}/members"
        headers = {"Idempotency-Key": str(uuid7())}
        body = {"userId": str(newcomer)}
        actor = member
        for _ in range(2):
            added = await client.post(path, headers=headers, json=body)
            assert added.status_code == 200, added.text
            assert set(added.json()["participantIds"]) == {
                str(owner),
                str(member),
                str(newcomer),
            }
            assert added.json()["version"] == 2
        assert verified == [newcomer]
        conflict = await client.post(
            path, headers=headers, json={"userId": str(stranger)}
        )
        assert conflict.status_code == 409
        actor = newcomer
        cards = (await client.get("/api/v1/dialogues/?view=groups-v1")).json()["items"]
        assert [card["dialogId"] for card in cards] == [str(group_id)]
        actor = stranger
        denied = await client.post(path, headers=headers, json=body)
        assert denied.status_code == 404
