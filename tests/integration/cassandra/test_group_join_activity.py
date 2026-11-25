from uuid import uuid7

import httpx2
import pytest

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_new_members_card_starts_with_previous_group_activity(cassandra_session):
    owner, peer, dialog = uuid7(), uuid7(), uuid7()
    actor = owner

    class Identity:
        async def require_registered_many(self, user_ids):
            assert set(user_ids) == {owner}

        async def require_registered(self, user_id):
            assert user_id == peer

    runtime = MessagingRuntime(
        cassandra_session, Identity(), None, CursorCodec(b"k" * 32)
    )
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: actor
    root = "/api/v1/dialogues"
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        created = await client.post(
            root + "/groups",
            headers={"Idempotency-Key": str(dialog)},
            json={"title": "Previous activity"},
        )
        assert created.status_code == 200
        message = await client.post(
            f"{root}/{dialog}/messages",
            json={"clientMessageId": str(uuid7()), "text": "Existing message"},
        )
        assert message.status_code == 200
        added = await client.post(
            f"{root}/{dialog}/members",
            headers={"Idempotency-Key": str(uuid7())},
            json={"userId": str(peer)},
        )
        assert added.status_code == 200
        actor = peer
        (card,) = (await client.get(root + "/?view=groups-v1")).json()["items"]
        assert card["lastPosition"] == 1
        assert card["lastMessage"] == message.json()["message"]
