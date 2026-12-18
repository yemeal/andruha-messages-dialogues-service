from datetime import datetime
from uuid import uuid7

import httpx2
import pytest

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_group_card_keeps_the_invitation_time_after_rename(cassandra_session):
    owner, peer, dialog = uuid7(), uuid7(), uuid7()
    actor = owner

    class RegisteredUsers:
        async def require_registered_many(self, user_ids):
            assert tuple(user_ids) == (owner,)

        async def require_registered(self, user_id):
            assert user_id == peer

    class Profiles:
        async def read(self, members, viewer_credential):
            pytest.fail("The group card must not read profiles when asked to omit them")

    runtime = MessagingRuntime(
        cassandra_session, RegisteredUsers(), None, CursorCodec(b"m" * 32), Profiles()
    )
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: actor
    root = "/api/v1/dialogues"
    resource = f"{root}/{dialog}"
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        created = await client.post(
            root + "/groups",
            headers={"Idempotency-Key": str(dialog)},
            json={"title": "Group"},
        )
        assert created.status_code == 200
        assert created.json().get("lastMemberAddedAt") is None
        original_time = datetime.fromisoformat(created.json()["createdAt"])

        added = await client.post(
            resource + "/members",
            headers={"Idempotency-Key": str(uuid7())},
            json={"userId": str(peer)},
        )
        assert added.status_code == 200
        invitation_time = added.json().get("lastMemberAddedAt")
        assert invitation_time is not None
        assert datetime.fromisoformat(invitation_time) >= original_time

        renamed = await client.patch(
            resource + "/group",
            headers={"Idempotency-Key": str(uuid7())},
            json={"title": "Renamed"},
        )
        assert renamed.status_code == 200
        for participant in (owner, peer):
            actor = participant
            response = await client.get(root + "/?view=groups-v1")
            assert response.status_code == 200
            (card,) = response.json()["items"]
            assert card["group"]["lastMemberAddedAt"] == invitation_time

        summary = await client.get(
            resource + "?view=groups-v1&includeProfiles=false",
            headers={"Authorization": "Bearer viewer"},
        )
        assert summary.status_code == 200
        assert summary.json()["group"]["version"] == renamed.json()["version"]
        assert summary.json()["profiles"] == []
