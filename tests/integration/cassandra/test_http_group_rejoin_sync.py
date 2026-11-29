from uuid import uuid7

import httpx2
import pytest

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_rejoin_is_visible_to_member_using_the_departure_cursor(
    cassandra_session,
):
    owner, member, group = uuid7(), uuid7(), uuid7()
    actor = owner

    class Identity:
        async def require_registered_many(self, user_ids):
            assert set(user_ids) == {owner, member}

        async def require_registered(self, user_id):
            assert user_id == member

    runtime = MessagingRuntime(
        cassandra_session, Identity(), None, CursorCodec(b"g" * 32)
    )
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: actor
    root = "/api/v1/dialogues"
    members = f"{root}/{group}/members"
    sync = root + "/sync?view=groups-v1"

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        created = await client.post(
            root + "/groups",
            headers={"Idempotency-Key": str(group)},
            json={"title": "Rejoin", "initialMemberIds": [str(member)]},
        )
        assert created.status_code == 200
        actor = member
        initial = (await client.get(sync)).json()["cursor"]
        actor = owner
        removed = await client.delete(
            members + f"/{member}", headers={"Idempotency-Key": str(uuid7())}
        )
        assert removed.status_code == 204
        actor = member
        departure = (await client.get(sync + "&cursor=" + initial)).json()
        assert [item["type"] for item in departure["items"]] == ["group.member_removed"]

        actor = owner
        headers = {"Idempotency-Key": str(uuid7())}
        for _ in range(2):
            added = await client.post(
                members, headers=headers, json={"userId": str(member)}
            )
            assert added.status_code == 200

        actor = member
        card = await client.get(f"{root}/{group}?view=groups-v1")
        assert card.status_code == 200
        access = (await client.get(sync + "&cursor=" + departure["cursor"])).json()
        assert [(item["type"], item["dialogId"]) for item in access["items"]] == [
            ("group.members_changed", str(group))
        ]
